'use strict';

// The caller supplies the same validated evidence used by the Markdown report.
function renderDensity(data) {
  const d = data.density;
  const target = document.querySelector('#daily .projection');
  const mib = 2 ** 20;
  const number = (value, digits = 1) => value.toLocaleString('en-US',
    {minimumFractionDigits: digits, maximumFractionDigits: digits});
  const gb = bytes => number(bytes / 1e9, 2) + ' GB';
  const ratio = value => number(value, 2) + '×';
  const seconds = value => number(value, 2) + ' s';
  const memory = value => number(value / mib) + ' MiB';
  const names = {blood:'Blood', rust:'Rust'};
  function add(parent, tag, text, style) {
    const child = document.createElement(tag);
    if (text !== undefined) child.textContent = text;
    if (style) child.className = style;
    parent.append(child);
    return child;
  }
  function select(parent, title, items) {
    const label = add(parent, 'label', title);
    const control = add(label, 'select');
    for (const [key, text] of Object.entries(items)) add(control, 'option', text).value = key;
    return control;
  }
  function table(parent, title, columns, rows) {
    const table = document.createElement('table');
    table.setAttribute('aria-label', title);
    const head = add(add(table, 'thead'), 'tr');
    for (const column of columns) add(head, 'th', column).scope = 'col';
    const body = add(table, 'tbody');
    for (const [label, ...values] of rows) {
      const row = add(body, 'tr');
      add(row, 'th', label).scope = 'row';
      values.forEach((text, i) => { add(row, 'td', text).dataset.label = columns[i + 1]; });
    }
    parent.replaceChildren(table);
  }

  document.getElementById('density')?.remove();
  const section = document.createElement('section');
  section.id = 'density';
  section.setAttribute('aria-labelledby', 'density-title');
  const heading = add(section, 'div', undefined, 'heading');
  add(heading, 'h2', 'How much difference does the codec make?').id = 'density-title';
  const engine = select(heading, 'Copy engine', names);
  engine.id = 'density-engine';
  const summary = add(section, 'p');
  summary.setAttribute('role', 'status');
  const copies = add(section, 'div');
  function showCopies() {
    const key = engine.value;
    const best = d.mounted.reduce((a, b) => a[key].physical_bytes <= b[key].physical_bytes ? a : b);
    summary.replaceChildren('A separate copy test used ' + gb(d.source.logical_bytes) + ' across ' + number(d.source.files, 0) +
      ' build files. The smallest ' + names[key] + ' store used ');
    add(summary, 'strong', gb(best[key].physical_bytes) + ' (' + ratio(best[key].original_ratio) + ' vs APFS)');
    summary.append(' with ' + best.label + '. The original used about ' + gb(d.original.apfs_unique_bytes) +
      ' counting full clones once. A 4× gain would require ' + gb(d.original.apfs_unique_bytes / 4) + ' or less.');
    table(copies, names[key] + ' single-copy storage and costs',
      ['Codec · block','Payload','Host store','By length','vs APFS','Write','Read','Helper CPU','Peak RAM'],
      d.mounted.map(row => {
        const s = row[key];
        return [row.label, ratio(row.payload), gb(s.physical_bytes), ratio(s.ratio), ratio(s.original_ratio),
          seconds(s.write_s), seconds(s.read_s), seconds(s.cpu_s), memory(s.peak_bytes)];
      }));
  }
  engine.addEventListener('change', showCopies);
  showCopies();
  const coverage = d.sample.method === 'full' ? 'full scan' : 'stratified sample';
  add(section, 'p', 'Payload uses a ' + memory(d.sample.logical_bytes) + ' ' + coverage +
    ' and excludes store metadata. Both store ratios use the whole store at checkpoint. By length uses the bytes applications see. ' +
    'The APFS comparison counts ' + number(d.original.full_clone_count, 0) + ' fully shared copies only once. ' +
    'Source inventories matched on counts and bytes. Each trial checked its own content hashes.', 'note');
  add(section, 'p', 'One copy per setting. Write includes reading the source, hashing and checkpoint. Read includes hashing after remount. ' +
    'CPU sums helper time through both checkpoints. Peak is the larger helper resident size across the mounts. Cache warmth can affect timings.', 'note');

  const details = add(section, 'details');
  add(details, 'summary', 'Codec speeds and experimental settings');
  const controls = add(details, 'div', undefined, 'heading');
  add(controls, 'strong', 'In-memory results');
  const block = select(controls, 'Block size', {64:'64 KiB', 128:'128 KiB', 1024:'1 MiB · experimental'});
  block.id = 'density-block';
  const codecs = add(details, 'div');
  function showCodecs() {
    table(codecs, 'Codec costs at ' + block.value + ' KiB',
      ['Codec','Payload','With sharing','Encode MiB/s','Decode MiB/s','Encode CPU ms','Decode CPU ms','Workspace KiB'],
      d.rows.filter(r => r.kib === Number(block.value)).map(r =>
        [r.label.split(' · ')[0], ratio(r.payload), ratio(r.unique), number(r.encode), number(r.decode),
          number(r.encode_cpu_ms), number(r.decode_cpu_ms), number(r.scratch_bytes / 1024)]));
  }
  block.addEventListener('change', showCodecs);
  showCodecs();
  add(details, 'p', 'Zstd and 1 MiB blocks are experimental and were tested in memory only. Each decoded block passed a byte comparison. ' +
    'Payload includes zero holes, raw fallback and a 32-byte digest per compressed block. Sharing counts matching aligned blocks in this sample. ' +
    'Timers cover codec calls. Workspace counts scratch or context allocations and excludes input and output buffers.');

  if (d.active.length) {
    add(section, 'h2', 'Build times with alternate codecs');
    const base = data.workloads.otto;
    const reference = base.native.timings_ms.edit;
    const rows = [];
    function workload(label, trials, bytes, cold, edit, cpu, peak) {
      const change = 100 * (edit / reference - 1);
      rows.push([label, number(trials, 0), gb(bytes), seconds(cold / 1000), seconds(edit / 1000),
        (change > 0 ? '+' : '') + number(change) + '%', cpu == null ? '—' : seconds(cpu / 1000),
        peak == null ? '—' : memory(peak)]);
    }
    workload('Native APFS', base.native.trials, base.native.allocated_bytes, base.native.timings_ms.cold, reference);
    for (const [key, name] of Object.entries(names)) {
      const runs = d.active.filter(row => row.engine === key);
      if (!runs.length) continue;
      const b = base[key];
      workload(name + ' · LZBITMAP · 64 KiB', b.trials, b.physical_bytes, b.timings_ms.cold,
        b.timings_ms.edit, b.helper.cpu_ms, b.helper.peak_rss_bytes);
      for (const r of runs) workload(name + ' · ' + r.label, r.trials, r.physical_bytes, r.cold_ms,
        r.edit_ms, r.cpu_ms, r.peak_bytes);
    }
    table(add(section, 'div'), 'Otto build times and storage after tests',
      ['Storage','Trials','Host','Clean build','Edit','Edit vs APFS','Helper CPU','Peak RAM'], rows);
    add(section, 'p', 'These are medians for the same Otto revision, compiler, job count, edits and tests. ' +
      'Allowing 5% extra time gives a budget of ' + seconds(reference * 1.05 / 1000) + ' per edit. ' +
      'Host storage includes test output. Helper CPU and peak resident memory cover the build through the final test checkpoint. ' +
      'Trial counts vary, so small differences are uncertain.', 'note');
  } else {
    add(section, 'p', 'These copy and codec timings do not measure the cost of a rebuild.', 'note');
  }
  target.after(section);
}
