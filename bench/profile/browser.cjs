// Validate the self-contained report in a private Chrome context, completely offline.
'use strict';
const assert = require('node:assert/strict');
const {realpathSync} = require('node:fs');
const {mkdtemp, readFile, rename, rmdir, unlink, writeFile} = require('node:fs/promises');
const {tmpdir} = require('node:os');
const {join} = require('node:path');
const {pathToFileURL} = require('node:url');
const {chromium} = require('playwright');

// Replace only a private test copy. Verify a real timer-driven reload, with
// no Playwright navigation after the file changes and no network connection.
async function follow(browser, file) {
  const dir = await mkdtemp(join(tmpdir(), 'smartdisk-refresh-'));
  const output = join(dir,'live.html'), next = join(dir,'next.html');
  const context = await browser.newContext({offline:true});
  try {
    const source = await readFile(new URL(file),'utf8');
    const pattern = /(<script type="application\/json" id="measurements">)([\s\S]*?)(<\/script>)/;
    const variant = (stage,changed=false) => source.replace(pattern, (_,start,raw,end) => {
      const data = {...JSON.parse(raw),stage,follow:true,live:false};
      if (changed) {
        // Synthetic ratios exercise a refresh in which the fastest setup
        // misses the space target, and two other settings tie on space.
        const fastest=data.day.slice(1).reduce((a,b)=>a.total<=b.total?a:b);
        data.day.forEach((scenario,i)=>{
          if (!i) return;
          scenario.ratio=scenario===fastest?1.5:3;
          data.joint[1].rows[i][4]=scenario.ratio.toFixed(2)+'×';
        });
      }
      return start + JSON.stringify(data).replaceAll('<','\\u003c') + end;
    });
    const page = await context.newPage();
    const issues = [];
    page.on('pageerror', err => issues.push(err.message));
    const url = pathToFileURL(output).href;
    page.on('request', req => { if (req.url() !== url) issues.push('Unexpected resource'); });
    await writeFile(output,variant('First measurement'),{flag:'wx',mode:0o600});
    await page.goto(url);
    assert.equal(await page.locator('#stage').innerText(),'First measurement');
    const pick=await page.evaluate(()=>{
      const setups=JSON.parse(document.querySelector('#measurements').textContent).day.slice(1);
      return setups.sort((a,b)=>a.total-b.total)[1].label;
    });
    await page.locator('#rustWork').selectOption('active:'+pick);
    await page.locator('[data-rust="150"]').click();
    await page.locator('#build-details summary').click();
    await writeFile(next,variant('Verified update',true),{flag:'wx',mode:0o600});
    await rename(next,output);
    await page.waitForEvent('load',{timeout:40000});
    assert.equal(await page.locator('#stage').innerText(),'Verified update');
    assert.equal(await page.locator('#rustUse').inputValue(),'150');
    assert.equal(await page.locator('#rustWork').inputValue(),'active:'+pick);
    assert.match(await page.locator('#assumptions').innerText(),/Rust takes 50 GB/);
    assert.ok((await page.locator('#pick').innerText()).includes(pick));
    assert.equal(await page.locator('#build-tables table:visible').count(),8);
    assert.deepEqual(issues, []);
    console.log('Chrome observed the replaced local file on its own');
  } finally {
    await context.close();
    for (const name of [output,next]) {
      try { await unlink(name); } catch (error) { if (error.code !== 'ENOENT') throw error; }
    }
    await rmdir(dir);
  }
}

async function run(browser, file, width, colorScheme) {
  const context = await browser.newContext({viewport:{width,height:850}, offline:true, colorScheme, locale:'en-US'});
  const page = await context.newPage();
  const issues = [];
  page.on('pageerror', e => issues.push(e.message));
  page.on('request', req => {
    if (req.url().split('#')[0] !== file) issues.push('Unexpected resource');
  });
  await page.goto(file);
  if (await page.locator('#trace-details').isVisible()) {
    const counts = await page.evaluate(() => {
      const d=JSON.parse(document.querySelector('#measurements').textContent);
      const experiments=d.experiments||[];
      return [experiments.filter(t=>t.title.startsWith('Repeat check') || t.title==='Which runs were repeated?' ||
        t.title==='Wait through the closing checkpoint').length,d.results.length+experiments.length,
        experiments.find(t=>t.title.startsWith('Repeat check'))?.rows.length];
    });
    assert.equal(await page.locator('#tests-summary table:visible').count(),counts[0]);
    if (counts[0]===3 && counts[2]===4) {
      const text=await page.locator('#first-attempts').innerText();
      assert.match(text,/when tested second.*when tested first/);
      assert.match(text,/-17\.0% when tested second \(88\.185 → 73\.184 s\)/);
    }
    assert.equal(await page.locator('#trace-details table:visible').count(),0);
    await page.locator('#trace-details summary').click();
    assert.equal(await page.locator('#trace-details table:visible').count(),counts[1]-counts[0]);
  }
  await page.locator('#build-details summary').click();
  assert.equal(await page.locator('#build-tables table:visible').count(),8);
  const check = async () => {
    const state = await page.evaluate(() => {
      const wide = [...document.querySelectorAll('section,.card,.stage,nav,table,select,input')].filter(e =>
        e.getBoundingClientRect().right > innerWidth + 1 || (e.tagName === 'SECTION' &&
         e.scrollWidth > e.clientWidth + 2));
      return {
        wide:wide.map(e => e.id || e.querySelector('h3')?.textContent || e.tagName),
        overflow:document.documentElement.scrollWidth > innerWidth,
        invalid:/\b(NaN|Infinity|undefined|null)\b/.test(document.body.innerText),
        missing:[...document.links].filter(a => !a.hash || !document.querySelector(a.hash)).map(a=>a.hash)
      };
    });
    assert.deepEqual(issues, []);
    assert.deepEqual(state, {wide:[], overflow:false, invalid:false, missing:[]}, JSON.stringify({width, state}));
  };
  const field = id => page.locator('#' + id);
  assert.match(await field('estimate').innerText(),/156\.9 GB saved · 1\.19×/);
  assert.match(await field('ceiling').innerText(),/780 GB.*1\.28×/);
  if (await field('category-examples').isVisible()) {
    const rows = field('categories').locator('tbody tr');
    assert.equal(await rows.count(),4);
    assert.match(await rows.nth(1).innerText(),/169\.54 GB.*46\.42 \/ 46\.47 GB/s);
    assert.match(await rows.nth(1).innerText(),/3\.65× \/ 3\.65×.*3\.37× \/ 3\.37×/s);
    assert.match(await rows.nth(3).innerText(),/0\.45× \/ 0\.45×/);
  }
  await check();
  if (await field('toggle').isVisible()) {
    await field('toggle').click();
    assert.equal(await field('state').innerText(), 'Updates paused');
  }
  await page.locator('[data-rust="70"]').click();
  assert.equal(await field('rustUse').inputValue(),'70');
  await field('goUse').fill('931');
  assert.match(await field('estimate').innerText(), /at most/);
  await field('goUse').fill('40');
  await field('rustWork').selectOption('1');
  assert.match(await field('estimate').innerText(),/30\.3 GB saved/);
  await field('goWork').selectOption('1');
  assert.match(await field('estimate').innerText(),/^0 GB saved/);
  await field('goWork').selectOption('3.78');
  assert.match(await field('estimate').innerText(),/^29\.4 GB saved/);
  const slow = await page.evaluate(() => JSON.parse(document.getElementById('measurements').textContent)
    .day.flatMap(s=>s.slow||[]).length);
  assert.ok((await field('command-counts').innerText()).includes((40-slow)+' of 40 edits'));
  assert.equal(await page.locator('#joint table').count(), slow ? 5 : 4);
  if (slow) assert.equal(await page.locator('#joint table').first().locator('tbody tr').count(), slow);
  assert.equal(await page.locator('#dayResult tbody tr').count(), 5);
  const expected = await page.evaluate(() => {
    const d = JSON.parse(document.getElementById('measurements').textContent);
    return d.day.map(r => r.total >= 120 ? (r.total/60).toFixed(2)+' min' : r.total.toFixed(2)+' s');
  });
  assert.deepEqual(await page.locator('#dayResult tbody td:nth-child(2)').allTextContents(),expected);
  for (const invalid of ['0.5', '-1', '10001', '']) {
    await field('dayEdits').fill(invalid);
    assert.equal(await page.locator('#dayResult tbody').count(),0);
  }
  await field('dayEdits').fill('0');
  await field('dayHits').fill('0');
  assert.match(await field('dayResult').innerText(),/at least one/);
  await field('dayCold').fill('1');
  assert.equal(await page.locator('#dayResult tbody tr').count(),5);
  await field('dayEdits').fill('10000');
  await check();
  if (await field('type-picker').isVisible()) {
    assert.equal(await field('fileKind').locator('option').count(),12);
    assert.match(await field('fileResult').innerText(),/LZMesh at 128 KiB.*5\.17×/);
    await field('anySpeed').click();
    assert.match(await field('fileResult').innerText(),/10 of 10.*LZRaven.*6\.50×/);
    await field('higherSpeed').click();
    assert.match(await field('fileResult').innerText(),/LZ4 at 128 KiB/);
    await field('fileWrite').fill('-1');
    assert.equal(await field('fileResult').locator('table').count(),0);
    await field('fileWrite').fill('999999');
    assert.match(await field('fileResult').innerText(),/None/);
    await field('anySpeed').click();
    for (let i=0;i<12;i++) {
      await field('fileKind').selectOption(String(i));
      assert.equal(await field('fileResult').locator('tbody tr').count(),3);
    }
    assert.match(await field('fileResult').innerText(),/under 5%/);
    await check();
  }
  if (width===1440 && colorScheme==='light') {
    const cases = await page.evaluate(() => {
      const [codec,size,input,policy] = document.querySelectorAll('#op-controls select');
      let count = 0;
      for (const c of codec.options) for (const b of size.options)
        for (const i of input.options) for (const m of policy.options) {
          codec.value = c.value;
          size.value = b.value;
          input.value = i.value;
          policy.value = m.value;
          policy.dispatchEvent(new Event('change'));
          const rows = document.querySelectorAll('#op-result tbody tr');
          if (rows.length !== 7 || /NaN|undefined|Infinity/.test(document.getElementById('op-result').textContent)) {
            throw new Error('Bad operation table');
          }
          count += rows.length;
        }
      return count;
    });
    assert.equal(cases,2520);
  }
  await field('opData').selectOption('entropy');
  await page.reload();
  if (await field('trace-details').isVisible()) {
    assert.ok(await page.locator('#trace-details table:visible').count());
  }
  assert.equal(await page.locator('#build-tables table:visible').count(),8);
  assert.equal(await field('opData').inputValue(),'entropy');
  assert.equal(await field('dayEdits').inputValue(),'10000');
  assert.equal(await field('rustUse').inputValue(),'70');
  if (await field('type-picker').isVisible()) {
    assert.equal(await field('fileKind').inputValue(),'11');
    assert.equal(await field('fileWrite').inputValue(),'0');
  }
  if (await field('toggle').isVisible()) {
    assert.equal(await field('state').innerText(), 'Updates paused');
    await Promise.all([page.waitForEvent('load'),field('toggle').click()]);
    assert.equal(await field('toggle').innerText(),'Pause updates');
  }
  await check();
  await context.close();
  console.log('Chrome passed',width,colorScheme);
}

(async () => {
  const file = pathToFileURL(realpathSync(process.argv[2])).href;
  const browser = await chromium.launch({channel:'chrome', headless:true});
  try {
    for (const color of ['light','dark']) {
      for (const width of [1440,1024,850,390,320]) await run(browser,file,width,color);
    }
    await follow(browser,file);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode=1; });
