'use strict';

function renderLiveRead(data) {
  const root = el('live-read');
  const report = data.live_read;
  if (!root || !report) return;
  root.replaceChildren();
  root.setAttribute('aria-labelledby', 'live-read-title');
  const add = (parent, tag, text, style) => {
    const child = node(tag, text, style);
    parent.append(child);
    return child;
  };
  const heading = add(root, 'div', undefined, 'heading');
  add(heading, 'h2', 'How much space does an open file use?').id = 'live-read-title';
  add(heading, 'span', amount(report.logical_bytes) + ' file · verified read-only mapping');
  add(root, 'p', 'The same reader opened identical file contents on each destination. SmartDisk used the builds ' +
    'profile with block sharing. Each trial checked both scans against the source digest and compared both ' +
    'copied files byte for byte after reopening.');
  function selector(parent, label, id, entries, value) {
    const menu = add(add(parent, 'label', label), 'select');
    menu.id = id;
    choices(id, entries, value);
    return menu;
  }
  const codec = selector(add(root, 'div', undefined, 'controls'), 'Compression and block size',
    'live-read-codec', report.codecs, 'lzbitmap');
  const setup = (parent, id) => { add(parent, 'div').id = 'live-read-' + id; };
  const status = add(root, 'p');
  status.setAttribute('role', 'status');
  setup(root, 'space');
  add(root, 'p', 'Open peak is the largest of five checkpoints per trial. Change compares that peak with the ' +
    'same trial’s baseline before mapping. Checkpoints can miss brief spikes. The ratio divides native ' +
    'allocation for both files by the whole SmartDisk backing allocation at their median open peaks.', 'note');
  const details = add(root, 'details');
  add(details, 'summary', 'Allocation at every open checkpoint');
  setup(details, 'timeline');
  add(root, 'h3', 'Random access');
  setup(root, 'random');
  add(root, 'p', 'Each pass timed ' + count(report.sample_count) + ' single-byte loads across ' +
    count(report.distinct_regions) + ' distinct 16 KiB regions. Per-load p50 and p95 include clock overhead. ' +
    'Totals include the sample digest. The repeat used the same offsets after both scans.', 'note');
  add(root, 'h3', 'Sequential reads including SHA-256 verification');
  if (report.independent_scan) {
    setup(root, 'independent');
    add(root, 'p', 'The separate scan starts on a fresh remount before any random probes. Native APFS ' +
      'reopens the file. Operating system caches may still be warm. The mixed read totals below exclude this scan.', 'note');
  }
  setup(root, 'scans');
  add(root, 'p', 'Native APFS reopened its recent copy. SmartDisk ejected, verified offline and remounted. ' +
    'Neither trial flushed system or hardware caches. The first scan followed the random probes. ' +
    'Time changes compare median elapsed times with native APFS.', 'note');
  const costHeading = add(root, 'div', undefined, 'heading');
  add(costHeading, 'h3', 'CPU and resident memory');
  const stage = selector(costHeading, 'Stage', 'live-read-stage', {
    total:'All stages', mapped:'Map before access', random:'First random pass', full:'First scan',
    repeat:'Second scan', random_repeat:'Repeat random pass', closed:'Close'
  }, 'total');
  setup(root, 'resources');
  add(root, 'p', 'Reader CPU covers timed work. Helper CPU includes checkpoint activity. Peak RSS is cumulative ' +
    'through the selected stage and may include file-backed pages from the mapping. Helper peak increase starts ' +
    'at the baseline after remount. System-wide cache and swap use were outside the test.', 'note');

  const rows = () => report.rows.filter(r => r.codec === null || r.codec === codec.value);
  const display = (id, columns, values) => table('live-read-' + id, ['Storage', ...columns],
    rows().map(r => [r.engine, ...values(r)]));
  const latency = ns => ns < 1000 ? format(ns, 0) + ' ns' : format(ns / 1000, 2) + ' µs';
  const relative = (r, key) => r.codec ? pct(r[key].vs_native_pct) : '—';
  function costs() {
    display('resources', ['Reader CPU', 'Reader peak RSS', 'Helper CPU', 'Helper peak RSS', 'Peak increase'], r => {
      const sample = r[stage.value];
      return [duration(sample.reader_cpu_ms), ram(sample.reader_peak_bytes), ...(r.codec ?
        [duration(sample.helper_cpu_ms), ram(sample.helper_peak_bytes),
          format(sample.helper_growth_bytes / 1048576, 2) + ' MiB'] : ['—', '—', '—'])];
    });
  }
  function update() {
    status.textContent = report.codecs[codec.value] + ' · medians across verified trials · ' +
      rows().map(r => names[r.engine] + ' ' + count(r.trials)).join(' · ');
    display('space', ['Before mapping', 'Open peak', 'Peak change', 'Closed', 'Ejected', 'Space ratio'], r => {
      const s = r.space;
      return [amount(s.before_mapping), amount(s.peak), (s.growth > 0 ? '+' : '') + count(s.growth) + ' B',
        amount(s.closed), r.codec ? amount(s.ejected) : '—', r.codec ? format(r.native_per_peak, 2) + '×' : '—'];
    });
    display('timeline', ['Mapped', 'Random', 'First scan', 'Second scan', 'Random repeat'], r =>
      ['mapped', 'random', 'full', 'repeat', 'random_repeat'].map(key => amount(r.space[key])));
    display('random', ['First p50 / p95', 'First total', 'vs APFS', 'Repeat p50 / p95', 'Repeat total', 'vs APFS'],
      r => ['random', 'random_repeat'].flatMap(key => [latency(r[key].p50_ns) + ' / ' + latency(r[key].p95_ns),
        duration(r[key].wall_ms), relative(r, key)]));
    if (report.independent_scan) {
      display('independent', ['Separate scan', 'vs APFS', 'MiB/s', 'Open peak', 'Reader CPU', 'Helper CPU'], r => {
        const s = r.independent;
        return [duration(s.wall_ms), relative(r, 'independent'), format(s.mib_per_s), amount(s.peak_disk_bytes),
          duration(s.reader_cpu_ms), r.codec ? duration(s.helper_cpu_ms) : '—'];
      });
    }
    display('scans', ['First scan', 'vs APFS', 'First MiB/s', 'Second scan', 'vs APFS', 'Second MiB/s'],
      r => ['full', 'repeat'].flatMap(key => [duration(r[key].wall_ms), relative(r, key), format(r[key].mib_per_s)]));
    costs();
  }
  codec.addEventListener('change', update);
  stage.addEventListener('change', costs);
  update();
}
