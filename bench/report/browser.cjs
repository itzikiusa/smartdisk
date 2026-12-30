// Exercise a complete local comparison using an existing Playwright installation.
// Run with Node, a rendered HTML file and optionally a new screenshot directory.
'use strict';
const assert = require('node:assert/strict');
const {mkdirSync, realpathSync} = require('node:fs');
const {join} = require('node:path');
const {pathToFileURL} = require('node:url');
const {chromium} = require('playwright');

async function run(browser, file, folder, width, colorScheme) {
  const errors = [];
  const context = await browser.newContext({viewport:{width, height:900}, colorScheme, offline:true});
  const page = await context.newPage();
  page.on('pageerror', e => errors.push(e.message));
  page.on('request', req => {
    if (!['file:', 'data:'].includes(new URL(req.url()).protocol)) errors.push('Network request from offline file');
  });
  await page.goto(file);
  const check = async tab => {
    const result = await page.evaluate(id => {
      const panel = document.getElementById(id);
      const bad = /\b(NaN|undefined|Infinity|null)\b/.exec(panel.innerText);
      const wide = [...panel.querySelectorAll('table, select, h2, input')].filter(item =>
        item.getBoundingClientRect().right > innerWidth + 1);
      return {active:!panel.hidden, invalid:bad && bad[0], overflow:document.documentElement.scrollWidth > innerWidth,
        wide:wide.map(e => e.id || e.parentElement.id || e.tagName)};
    }, tab);
    assert.deepEqual(errors, []);
    assert.deepEqual(result, {active:true, invalid:null, overflow:false, wide:[]}, tab + ' ' + width);
  };
  const shot = async id => {
    if (!folder) return;
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({path:join(folder, [colorScheme, width, id].join('-') + '.png')});
  };
  const all = async id => page.locator('#' + id).evaluate(select => {
    if (!select.options.length) throw new Error('Empty selector ' + select.id);
    for (const item of Array.from(select.options)) {
      select.value = item.value;
      select.dispatchEvent(new Event('change', {bubbles:true}));
    }
  });
  const select = async (key, value) => page.locator('#' + key).selectOption(value);
  for (const tab of ['daily','speed','engine','files','safety']) {
    const control = page.locator('nav button[aria-controls="' + tab + '"]');
    await control.click();
    assert.equal(await control.getAttribute('aria-pressed'), 'true');
    await check(tab);
    await shot(tab);
    await page.locator('#' + tab + ' details').evaluateAll(details => details.forEach(d => d.open = true));
    if (tab === 'daily') {
      for (const id of ['stage','task','phase','go-profile','go-phase','mix-stage','mix-go-sample','mix-go']) {
        if (id === 'mix-go') await page.locator('#mix-go').fill('40');
        else await all(id);
      }
      await page.locator('#mix-drive').fill('200');
      assert.match(await page.locator('#mix-error').innerText(), /exceed/);
      await page.locator('#mix-drive').fill('1000');
      assert.match(await page.locator('#mix-summary').innerText(), /APFS once/);
      const reference = page.locator('#mix-planner tbody tr').filter({hasText:'APFS once'});
      const original = await reference.innerText();
      await select('mix-stage', 'placement-0');
      assert.equal(await reference.innerText(), original);
      await select('mix-stage', 'trees');
      await select('mix-go-sample', 'tools');
      assert.equal(await reference.innerText(), original);
      await select('mix-goal', '4');
      assert.match(await page.locator('#mix-summary').innerText(), /780 GB/);
      assert.match(await page.locator('#mix-goal-status').innerText(), /impossible/);
      await page.locator('#mix-rust').fill('0');
      await page.locator('#mix-go').fill('0');
      assert.match(await page.locator('#mix-summary').innerText(), /stays at 1×/);
    } else if (tab === 'speed') {
      assert.match(await page.locator('#workflow-note').innerText(), /helper matches/);
      const estimates = page.locator('#day-estimate tbody tr');
      assert.ok(await estimates.count() >= 2);
      const day = await page.locator('#day-estimate').innerText();
      assert.match(day, /Rust/);
      assert.match(day, /Blood/);
      assert.doesNotMatch(day, /Changed ranges|Python/);
      await page.locator('#day-edit').fill('0');
      await page.locator('#day-warm').fill('0');
      assert.equal(await estimates.count(), 0);
      assert.match(await page.locator('#day-error').innerText(), /at least one/);
      await page.locator('#day-cold').fill('1');
      assert.ok(await estimates.count() >= 2);
      await page.locator('#day-edit').fill('0.5');
      assert.equal(await estimates.count(), 0);
      await page.locator('#day-edit').fill('6');
      await page.locator('#day-warm').fill('6');
      await page.locator('#day-cold').fill('0');
      assert.equal(await page.locator('#day-estimate').innerText(), day);
      await select('workflow-clock', 'checked_');
      assert.notEqual(await page.locator('#day-estimate').innerText(), day);
      await select('workflow-clock', '');
      for (const [value, label] of [['total_pct', 'total wait'], ['delta_pct', 'median edit'], ['high_pct', 'worst edit']]) {
        await select('workflow-budget', value);
        assert.ok((await page.locator('#workflow-answer').innerText()).includes(label));
      }
      for (const id of ['workflow-trial','workflow-clock','workflow-goal','native-trial','native-task',
        'paired-run','paired-clock','paired-goal','tree-run','tree-count','read-variant','rewrite-run']) await all(id);
      assert.ok(await page.locator('#workflow-totals tbody tr').count() > 1);
      assert.ok(await page.locator('#workflow-samples tbody tr').count() > 0);
      assert.ok(await page.locator('#workflow-slowest tbody tr').count() > 0);
      assert.equal(await page.locator('#native-edit tbody tr').count(), 6);
      assert.equal(await page.locator('#tree-storage tbody tr').count(), 3);
      assert.equal(await page.locator('#tree-cpu tbody tr').count(), 3);
      await select('tree-count', '1');
      assert.match(await page.locator('#tree-budget').innerText(), /[01]\/1\b/);
      await all('tree-count');
      const count = await page.locator('#tree-count').inputValue();
      assert.match(await page.locator('#tree-budget').innerText(), new RegExp('/' + count + '\\b'));
    } else if (tab === 'engine') {
      assert.equal(await page.locator('#heap-totals tbody tr').count(), 4);
      if (width === 1280 && colorScheme === 'light') {
        const counts = await page.evaluate(() => {
          const d = JSON.parse(document.getElementById('data').textContent);
          const set = (id, value) => {
            const control = document.getElementById(id);
            control.value = value;
            if (control.value !== value) throw new Error('Missing ' + id + ' option ' + value);
          };
          for (const [records, controls, target] of [[d.cases,['buffers','codec','block','payload','operation'],'engine-data'],
            [d.heap,['buffers','codec','block','probe'],'heap-data']]) {
            for (const key of Object.keys(records)) {
              const values = key.split('/');
              for (const [i, name] of controls.entries()) {
                set(name, values[i]);
                if (name === 'block' && target === 'heap-data') document.getElementById(name).dispatchEvent(new Event('change'));
              }
              document.getElementById(controls.at(-1)).dispatchEvent(new Event('change'));
              const table = document.getElementById(target);
              if (table.querySelectorAll('tbody tr').length !== 2 || /\b(NaN|undefined|Infinity)\b/.test(table.textContent)) {
                throw new Error('Incomplete comparison ' + key);
              }
            }
          }
          return [Object.keys(d.cases).length, Object.keys(d.heap).length];
        });
        assert.deepEqual(counts, [2520, 276]);
      } else {
        for (const id of ['buffers','codec','block','payload','operation','probe']) await all(id);
      }
    } else if (tab === 'files') {
      for (const id of ['sets','live-read-codec','live-read-stage']) await all(id);
    } else {
      assert.ok(await page.locator('#checks dd').count() > 10);
    }
    await check(tab);
  }
  await context.close();
  assert.deepEqual(errors, []);
  console.log('Passed all sections at', width, colorScheme);
}

(async () => {
  const file = pathToFileURL(realpathSync(process.argv[2])).href;
  const folder = process.argv[3];
  if (folder) mkdirSync(folder);
  const browser = await chromium.launch({headless:true});
  try {
    for (const width of [1280, 940, 768, 390]) {
      for (const scheme of ['light','dark']) await run(browser, file, folder, width, scheme);
    }
  } finally { await browser.close(); }
})().catch(e => {
  console.error(e);
  process.exitCode = 1;
});
