'use strict';

function renderSharing(data) {
  const root = document.getElementById('sharing-evidence');
  const report = data.sharing;
  const engine = {blood:'Blood', rust:'Rust'};
  const language = {go:'Go', rust:'Rust'};
  const count = value => value.toLocaleString('en-US', {maximumFractionDigits:1});
  const percent = value => value > 0 && value < 0.005 ? '<0.01%' : value.toFixed(2) + '%';
  const amount = value => value >= 1e9 ? (value / 1e9).toFixed(2) + ' GB' :
    value >= 1e6 ? (value / 1e6).toFixed(2) + ' MB' : count(value) + ' B';
  function add(container, tag, text, style) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (style) element.className = style;
    container.append(element);
    return element;
  }
  function table(parent, title, columns, rows) {
    const grid = add(parent, 'table');
    grid.setAttribute('aria-label', title);
    const head = grid.createTHead().insertRow();
    for (const text of columns) add(head, 'th', text).scope = 'col';
    const body = grid.createTBody();
    for (const [key, ...values] of rows) {
      const row = body.insertRow();
      add(row, 'th', engine[key] || key, engine[key] && key).scope = 'row';
      values.forEach((value, i) => { add(row, 'td', value).dataset.label = columns[i + 1]; });
    }
  }

  root.replaceChildren();
  root.setAttribute('aria-labelledby', 'sharing-title');
  const heading = add(root, 'div', undefined, 'heading');
  add(heading, 'h2', 'What did automatic block sharing save?').id = 'sharing-title';
  add(heading, 'span', 'Verified after eject · 64 KiB blocks');
  add(root, 'p', 'SmartDisk can store identical blocks once. These additional savings within the compressed ' +
    'payload already contribute to the host storage results. Compiler cache hits avoid work before blocks ' +
    'reach SmartDisk.');
  const controls = add(root, 'div', undefined, 'controls');
  const menu = add(add(controls, 'label', 'Workload'), 'select');
  menu.id = 'sharing-case';
  const choices = new Map();
  for (const [group, title] of [['compiler', 'Build comparisons'], ['languages', 'Language cache tests'],
    ['copies', 'Repeated copies']]) {
    const list = add(menu, 'optgroup');
    list.label = title;
    for (const row of report[group]) {
      if (!choices.has(row.name)) {
        add(list, 'option', row.name).value = row.name;
        choices.set(row.name, {group, rows:[]});
      }
      choices.get(row.name).rows.push(row);
    }
  }
  const results = add(root, 'div');
  results.setAttribute('aria-live', 'polite');
  const method = add(root, 'details');
  add(method, 'summary', 'How sharing was measured');
  const payload = add(method, 'div');
  add(method, 'p', 'Repeat references equal mapped blocks minus distinct objects. Saved bytes equal the encoded ' +
    'size counted once per reference minus the size counted once per stored object. The percentage uses ' +
    'the per-reference size. Holes, SQLite overhead and data already shared by APFS or a compiler are ' +
    'outside this calculation. Mapped blocks can contain APFS metadata.');
  add(method, 'p', 'Measured shows the number of verified images with counters out of all trials for that writer. ' +
    'Each column shows a median. The calculation uses each image’s own counts and payloads before taking ' +
    'medians, so the displayed columns may not add up exactly.');
  function update() {
    const {group, rows} = choices.get(menu.value);
    results.replaceChildren();
    payload.replaceChildren();
    const sample = rows[0];
    if (group === 'copies') {
      add(results, 'p', 'Each set contains the same files written again by byte stream. These copies favor ' +
        'sharing and cannot predict independent worktree savings. ' + (rows.length === 1 ?
          engine[report.reader] + ' verified and reopened the image after handoff from ' + engine[sample.engine] + '.' :
          'After three copies, the test replaced selected files, deleted one set and compacted the store.'));
    } else if (group === 'languages') {
      add(results, 'p', 'One synthetic run per engine and language. Each stage measures the whole image. ' +
        'The second stage adds a checkout and the last stage reopens both checkouts after another remount.');
    } else {
      add(results, 'p', 'The worktree trials shared one Go build cache and used separate Cargo output directories. ' +
        'Outputs stayed in place through verification. Measured shows how many runs recorded sharing counters.');
    }
    table(results, 'Block sharing for ' + menu.value,
      ['Writer', 'Measured', 'Mapped blocks', 'Objects', 'Repeat references', 'Saved bytes', 'Saved %'],
      rows.map(r => [r.engine, r.trials + '/' + r.total, count(r.slots), count(r.objects), count(r.duplicates),
        count(r.saved_bytes), percent(r.saved_pct)]));
    table(payload, 'Encoded payload for ' + menu.value, ['Writer', 'Per reference', 'Per object', 'Saved'],
      rows.map(r => [r.engine, amount(r.unshared_bytes), amount(r.stored_bytes), amount(r.saved_bytes)]));
  }
  menu.addEventListener('change', update);
  update();

  const cost = report.cost;
  const section = add(root, 'section');
  section.setAttribute('aria-labelledby', 'sharing-cost-title');
  const headingCost = add(section, 'div', undefined, 'heading');
  add(headingCost, 'h2', 'What did sharing cost on worktrees?').id = 'sharing-cost-title';
  add(headingCost, 'span', cost.rounds + ' trials per setting · medians');
  add(section, 'p', 'Both groups used LZBITMAP and 64 KiB blocks. With sharing off, each mapped block had ' +
    'its own encoded payload. The groups ran separately. Each rotated all six orders of native APFS, Blood ' +
    'and Rust. The two native controls show how much timing varied without changing APFS settings.');
  const options = add(section, 'div', undefined, 'controls');
  function selector(id, label, items) {
    const select = add(add(options, 'label', label), 'select');
    select.id = id;
    for (const [value, title] of Object.entries(items)) add(select, 'option', title).value = value;
    select.addEventListener('change', showCost);
    return select;
  }
  const task = selector('sharing-cost-language', 'Worktrees', {rust:'Rust', go:'Go'});
  const phase = selector('sharing-cost-phase', 'Operation', {
    edit:'Rebuild after edit', cold:'Clean build', unchanged:'Unchanged build',
    switch_new:'Build second worktree', switch_back:'Return to first worktree'
  });
  const comparison = add(section, 'div');
  comparison.setAttribute('aria-live', 'polite');
  const duration = ms => ms >= 1000 ? (ms / 1000).toFixed(3) + ' s' : ms.toFixed(2) + ' ms';
  const change = (on, off) => (on > off ? '+' : '') + (100 * (on / off - 1)).toFixed(1) + '%';
  const memory = bytes => (bytes / 1048576).toFixed(1) + ' MiB';
  function showCost() {
    comparison.replaceChildren();
    const lang = task.value, op = phase.value;
    const off = cost.off[lang], on = cost.on[lang];
    const a = off.native.times[op], b = on.native.times[op];
    const timeRows = [], spaceRows = [];
    for (const side of ['native', 'blood', 'rust']) {
      const control = side === 'native';
      const name = control ? 'Native APFS' : side;
      const before = off[side], after = on[side];
      const x = before.times[op], y = after.times[op];
      timeRows.push([name, duration(x), duration(y), change(y, x),
        control ? '—' : change(x, a), control ? '—' : change(y, b)]);
      const pair = (key, format) => control ? '—' : format(before[key]) + ' → ' + format(after[key]);
      spaceRows.push([name, amount(before.host_bytes), amount(after.host_bytes),
        change(after.host_bytes, before.host_bytes), pair('cpu_ms', duration), pair('peak_rss_bytes', memory)]);
    }
    const calls = cost.rounds * (op === 'edit' || op === 'unchanged' ? cost.edits : 1);
    add(comparison, 'p', calls + ' commands per configuration. ' +
      (op === 'edit' ? 'Timing includes saving the edit. ' : '') +
      'The 5% time budget is ' + duration(1.05 * a) + ' in the off group and ' + duration(1.05 * b) +
      ' in the on group. Each uses its own native control.');
    table(comparison, 'Elapsed time for ' + language[lang] + ' worktrees',
      ['Storage', 'Sharing off', 'Sharing on', 'Change', 'Off vs APFS', 'On vs APFS'], timeRows);
    table(comparison, 'Whole workload for ' + language[lang] + ' worktrees',
      ['Storage', 'Host off', 'Host on', 'Change', 'Helper CPU', 'Helper peak RSS'], spaceRows);
  }
  showCost();
  add(section, 'p', 'Change compares on with off. A negative value means the on group used less time or space. ' +
    'The second table covers both worktrees at the final checkpoint, including mounted storage metadata. ' +
    'Helper CPU spans the workload from the initial checkpoint. Peak RSS covers the helper through the ' +
    'final checkpoint. Pairs show off → on. Background activity can affect small differences.', 'note');

  const proof = add(root, 'details');
  add(proof, 'summary', 'Did both checkouts reuse the same dependency?');
  add(proof, 'p', 'Each run fetched one generated dependency, disconnected the local origin and performed ' +
    'ten builds. Native and mounted runs had to show the same cache hits. The test checked cached files ' +
    'and compiled archives by inode and digest, ran the binaries and reopened the mounted caches twice.');
  add(proof, 'p', 'Go shared the module and build caches, so checkout B reused the compiled dependency. ' +
    'Rust shared the Git checkout under Cargo home. B compiled the library in its own output directory. ' +
    'A dependency hit can still involve linking the application.');
  table(proof, 'Verified cache reuse across two checkouts',
    ['Fixture · engine', 'Checked files', 'Identity checks', 'Dependency hits', 'First B build', 'Archives'],
    report.proof.map(p => [language[p.language] + ' · ' + engine[p.engine], p.files, p.identity_checks,
      p.hits + '/' + p.calls, p.switch ? 'Reused' : 'Compiled', p.archives]));
  table(proof, 'Final storage in the synthetic dependency probes',
    ['Fixture · engine', 'Checked dependency', 'Native cache', 'Mounted store'],
    report.proof.map(p => [language[p.language] + ' · ' + engine[p.engine], amount(p.dependency_bytes),
      amount(p.native_bytes), amount(p.physical_bytes)]));
  const routes = report.routes;
  add(proof, 'p', 'Final checkpoint sizes include the configured caches. Go executables stayed outside the ' +
    'cache. Each engine also accepted ' + routes.accepted + ' routing commands, including ' + routes.overrides +
    ' folder overrides, and rejected ' + routes.rejected + ' invalid commands before launching their children.');
}
