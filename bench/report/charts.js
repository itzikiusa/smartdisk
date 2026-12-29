'use strict';
const el = id => document.getElementById(id);
const data = JSON.parse(el('data').textContent);
const engines = ['blood', 'rust'];
const sides = ['native', ...engines];
const names = {native:'Native APFS', blood:'Blood', rust:'Rust'};
const labels = {
  otto:'Otto · full Rust project', rust:'Rust · two worktrees', go:'Go · shared cache',
  development:'Source files', logs:'Log rotation', wal:'SQLite · WAL', delete:'SQLite · DELETE'
};
const operations = {
  cold:'Clean build', edit:'Rebuild after edit', warm:'No changes after edit',
  unchanged:'No changes', restore:'Restore source', 'core-tests':'Core tests',
  switch_new:'Build second checkout', switch_back:'Return to first checkout', total:'Timed operations',
  create:'Create files', metadata:'Metadata queries', random_read:'Random reads', atomic_save:'Atomic saves',
  patch:'In-place edits', rotate:'Rotation', append_fsync:'Append and sync', tail_read:'Read tail',
  initialize:'Initialize database', insert_commit:'Insert and commit', update_commit:'Update and commit',
  checkpoint:'Checkpoint', close:'Close', reopen:'Reopen', open:'Open database'
};
const format = (n, decimals = 1) => Number(n).toLocaleString('en-US',
  {maximumFractionDigits:decimals, minimumFractionDigits:decimals});
const count = n => format(n, 0);
const amount = n => n >= 1e9 ? format(n / 1e9, 2) + ' GB' :
  n >= 1e6 ? format(n / 1e6, 2) + ' MB' : count(n / 1e3) + ' kB';
const ram = n => format(n / 1048576) + ' MiB';
const duration = ms => ms >= 1000 ? format(ms / 1000, 2) + ' s' : ms >= 1 ?
  format(ms, 2) + ' ms' : format(ms * 1000, 1) + ' µs';
const pct = (n, decimals = 1) => (n > 0 ? '+' : n < 0 ? '−' : '') + format(Math.abs(n), decimals) + '%';
const delta = (n, base) => 100 * (n / base - 1);
const val = id => el(id).value;
function node(tag, text, style) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
  if (style) item.className = style;
  return item;
}
function choices(id, items, selected) {
  const select = el(id);
  select.replaceChildren();
  for (const [key, text] of Object.entries(items)) select.add(new Option(text, key));
  if (selected in items) select.value = selected;
}
function table(id, titles, rows) {
  const table = node('table');
  const head = table.createTHead().insertRow();
  for (const title of titles) {
    const th = node('th', title);
    th.scope = 'col';
    head.append(th);
  }
  const body = table.createTBody();
  for (const [name, ...cells] of rows) {
    const row = body.insertRow();
    const th = node('th', names[name] || name, names[name] ? name : '');
    th.scope = 'row';
    row.append(th);
    cells.forEach((item, i) => {
      const td = row.insertCell();
      td.dataset.label = titles[i + 1];
      td.textContent = item;
    });
  }
  el(id).replaceChildren(table);
}
function bars(id, values, units, mark) {
  const target = el(id);
  const maximum = Math.max(...values, mark ? 1.09 * values[0] : 0);
  target.replaceChildren();
  values.forEach((value, i) => {
    const name = sides[i];
    const label = node('div', undefined, 'barhead');
    label.append(node('strong', names[name], name), node('b', units(value)));
    if (i) {
      const change = delta(value, values[0]);
      label.append(node('span', mark ? pct(change) : format(values[0] / value, 2) + '×'));
    }
    const rail = node('div', undefined, 'rail');
    rail.setAttribute('aria-hidden','true');
    const fill = node('div', undefined, 'fill ' + name);
    fill.style.width = value * 100 / maximum + '%';
    rail.append(fill);
    if (mark) {
      const line = node('div', undefined, 'line');
      line.style.left = values[0] * 105 / maximum + '%';
      rail.append(line);
    }
    target.append(label, rail);
  });
}
function placement() {
  const sample = data.workloads[val('task')];
  return sides.map(k => sample[k].stages ? sample[k].stages[val('stage')] : sample[k]);
}
function goTools(preset) {
  const profiles = [preset, ...(preset.alternatives || [])];
  el('go-tools').hidden = false;
  choices('go-profile', profiles.map(p => p.label), '0');
  function update() {
    const sample = profiles[val('go-profile')];
    el('go-method').textContent = `Built the standard library, Go driver, formatter, compiler and linker from ${sample.version} with ${sample.jobs} jobs in ${sample.rounds} rounds. Each cache started empty. SmartDisk builds ran through the Go extension. Native builds ran directly. All cache files matched after reopening. Cache hits recompiled zero packages. The reopened hit follows a full readback. Time changes compare matched rounds. Host space includes the full store before eject.`;
    table('go-cost', ['Cache','Command CPU','Helper CPU','Helper peak RSS','Reused blocks','Saved payload'], sides.map(side => {
      const c = sample.cases[side];
      return [side, duration(c.command_cpu), ...(side === 'native' ? ['—','—','—','—'] :
        [duration(c.helper_cpu), ram(c.rss), count(c.repeated_blocks), amount(c.saved_payload)])];
    }));
    const phase = val('go-phase');
    table('go-times', ['Cache','Wait','vs native','Within 5%','Files','Host space','Gain'], sides.map(side => {
      const c = sample.cases[side];
      return [side, duration(c[phase]), side === 'native' ? '—' : pct(c[phase + '_pct']),
        side === 'native' ? '—' : c[phase + '_within'] + '/' + sample.rounds,
        count(c.files), amount(c.host), format(c.ratio, 2) + '×'];
    }));
  }
  el('go-phase').addEventListener('change', update);
  el('go-profile').addEventListener('change', update);
  update();
}
function nativeCaches(sample) {
  const trials = [...sample.cargo, sample.go];
  const phases = {cold:'First build before packing', first:'First cache hit', edit:'Rebuild after an edit',
    warm:'Warm cache hit', restore:'Restore source', reopened:'Hit after reading all files',
    session:'Total of edits and follow-up hits'};
  const stages = {cold:'After build', ready:'After copy', edited:'After edits', restored:'After restore',
    source:'After build', before:'After copy', after:'After hits', final:'After readback'};
  el('native-apfs').hidden = false;
  choices('native-trial', trials.map((t, i) => (t.edits ? 'Trial ' + (i + 1) + ' · ' : '') + t.label), '0');
  function selectPhase() {
    const row = trials[val('native-trial')];
    const p = row.times[val('native-task')];
    const compare = val('native-task') !== 'cold';
    table('native-time', ['Build folder','Command time','vs control','Within 5%','CPU time','Peak RSS'],
      [['Ordinary APFS',duration(p.native.wall_ms),'—','—',duration(p.native.cpu_ms),ram(p.native.peak_rss_bytes)],
       [compare ? 'Compressed copy' : 'Before copying', duration(p.packed.wall_ms),
        compare ? pct(p.delta_pct) : '—', compare ? p.within_5pct + '/' + p.pairs : '—',
        duration(p.packed.cpu_ms),ram(p.packed.peak_rss_bytes)]]);
  }
  function selectTrial() {
    const row = trials[val('native-trial')];
    choices('native-task', Object.fromEntries(Object.keys(row.times).map(k => [k, phases[k]])), row.edits ? 'edit' : 'warm');
    table('native-space', ['Active files','Ordinary APFS','Copy side','Gain','Compressed files'],
      Object.entries(row.storage).map(([k, s]) => [stages[k],amount(s.native_bytes),amount(s.packed_bytes),
        k === 'source' || k === 'cold' ? '—' : format(s.ratio, 2) + '×', count(s.compressed_files)]));
    const c = row.pack;
    el('native-cost').textContent = 'One-time cost outside the build clock was ' + duration(c.wall_ms) +
      ' (' + duration(c.copy_wall_ms) + ' to copy and ' + duration(c.verify_wall_ms) + ' to verify and publish). ' +
      'Packing used ' + duration(c.cpu_ms) + ' of CPU. The system copier peaked at ' + ram(c.peak_rss_bytes) + '.';
    el('native-basis').textContent = (row.edits
      ? 'Cargo used ' + row.jobs + ' jobs and ' + row.edits + ' paired edits. Space includes the active cache and executable. ' +
        'The session total adds all edits and one cache hit after each edit. It excludes the initial build, packing and source restoration. '
      : row.version + ' used ' + row.jobs + ' jobs in ' + row.rounds + ' paired rounds. Space includes the active cache. ') +
      'The measurement excludes the previous copy and temporary files. Keeping both versions requires more space. ' +
      'The percentages compare matched times. Each peak is the highest process RSS observed for that command.';
    selectPhase();
  }
  table('native-edit', ['Action','File size','Host allocation','Compressed'],
    sample.edit.states.map(s => [s.label,amount(s.logical_bytes),amount(s.allocated_bytes),s.compressed ? 'Yes' : 'No']));
  el('native-trial').addEventListener('change', selectTrial);
  el('native-task').addEventListener('change', selectPhase);
  selectTrial();
}
function projection() {
  const sizes = placement();
  const capacity = el('capacity');
  const output = el('estimate');
  if (!capacity.checkValidity() || !val('capacity')) {
    output.textContent = 'Enter 1 to 4,096 GB.';
    return;
  }
  output.textContent = engines.map((e, i) => {
    const s = sizes[i + 1];
    return names[e] + '  ' + format(Number(capacity.value) * s.physical_bytes / s.logical_bytes) + ' GB';
  }).join('\n');
}
function daily() {
  const task = val('task');
  const phase = val('phase');
  const items = data.workloads[task];
  const times = sides.map(e => items[e].timings_ms[phase]);
  const sized = placement();
  const bytes = sized.map((s, i) => i ? s.physical_bytes : s.apfs_unique_bytes ?? s.stat_allocated_bytes ?? s.allocated_bytes);
  const changes = times.slice(1).map(n => delta(n, times[0]));
  const spread = a => {
    const low = Math.min(...a), high = Math.max(...a);
    return pct(low) === pct(high) ? pct(low) : pct(low) + ' to ' + pct(high);
  };
  const fits = changes.filter(d => d <= 5).length;
  const summary = el('summary');
  const within = changes.findIndex(n => n <= 5);
  summary.replaceChildren('Against native APFS, disk use changed by ',
    node('strong', spread(bytes.slice(1).map(n => delta(n, bytes[0])))),
    ' and elapsed time by ', node('strong', spread(changes)), '. ',
    node('span', fits === 0 ? 'Both exceeded 5% extra time.' :
      (fits === 2 ? 'Both' : names[engines[within]]) + ' stayed within 5% extra time.', fits ? 'good' : 'cost'));
  bars('storage', bytes, amount, false);
  bars('elapsed', times, duration, true);
  const project = task === 'otto';
  const compiler = Boolean(items.native.compiler_cpu_ms);
  const compilerMemory = Boolean(items.native.compiler_peak_rss_bytes);
  const note = project ? 'Both Cargo output directories were on the measured filesystem. The source edit on the host finished before timing started. ' +
    'Incremental compilation was ' + (data.project.incremental ? 'enabled.' : 'disabled.') :
    compiler ? 'The source edit on the host was timed with the rebuild. Space includes outputs from both worktrees.' :
    'The fixture used fresh storage for every trial. Total time sums the timed operations and excludes verification.';
  el('context').textContent = 'Dotted line at native time +5%. Ratios use native file allocation divided by total backing allocation. ' + note;
  el('repeat').textContent = count(items.native.trials) + ' trials per side · medians';
  const columns = ['Storage', ...(compiler ? ['Compiler CPU'] : []), ...(compilerMemory ? ['Command peak RSS'] : []),
    'Helper CPU', 'Helper peak RAM',
    'Read requests', 'Write requests', 'Sync calls'];
  table('resources', columns, sides.map(e => {
    const item = items[e], h = item.helper;
    return [e, ...(compiler ? [duration(item.compiler_cpu_ms[phase])] : []),
      ...(compilerMemory ? [ram(item.compiler_peak_rss_bytes[phase])] : []),
      ...(h ? [duration(h.cpu_ms), ram(h.peak_rss_bytes), count(h.reads), count(h.writes), count(h.syncs)]
        : ['—','—','—','—','—'])];
  }));
  el('basis').textContent = (compiler ? 'Compiler CPU covers the selected operation. ' : '') +
    (compilerMemory ? 'Command peak RSS is the median peak reported by Darwin for each Cargo invocation. Process peaks can occur at different times. ' : '') +
    'Helper counters cover the entire workload through its last checkpoint, including synchronization. RAM is the median peak resident size of that process. Native APFS runs without this helper. OS caches and the app window are outside the measurement.';
  table('sizes', ['Storage','File lengths','File allocation','Inside APFS','On host'], sides.map((e, i) => {
    const s = sized[i];
    return [e, amount(s.logical_bytes), amount(s.apfs_unique_bytes ?? s.stat_allocated_bytes ?? s.allocated_bytes),
      i ? amount(s.used_bytes) : '—', amount(bytes[i])];
  }));
  const actions = ['create','mount','eject','verify'];
  table('lifecycle', ['Engine','Create','Mount','Eject','Verify'], engines.map(e =>
    [e, ...actions.map(a => duration(items[e][a + '_ms']))]));
  el('variation').textContent = project ? 'Observed range for this operation across all samples. ' +
    sides.map(e => names[e] + ' ' + items[e].range_ms[phase].map(duration).join(' – ')).join(' · ') +
    '. Each run passed ' + count(items.native.tests) + ' core tests and the mounted outputs matched after remount.' :
    'Helper command times include mount-table checks. Each round ran all three configurations. Median of the individual round changes for the selected operation was ' +
    engines.map(e => names[e] + ' ' + pct(items[e].paired_overhead_pct[phase])).join(' and ') + '.';
  projection();
}
function selectTask() {
  const task = val('task');
  const keys = Object.keys(data.workloads[task].native.timings_ms);
  choices('phase', Object.fromEntries(keys.map(k => [k, operations[k] || k.replaceAll('_', ' ')])),
    keys.includes('edit') ? 'edit' : 'total');
  el('stage-label').hidden = task !== 'otto';
  daily();
}
function probe() {
  const base = ['buffers','codec','block'].map(val).join('/');
  const heap = data.heap[base + '/' + val('probe')];
  table('heap-data', ['Engine','Setup calls','Setup bytes','First calls','First bytes','Warm calls/op','Warm bytes/op','Warm maps/op'],
    engines.map(e => [e, count(heap[e][3]), count(heap[e][4]), count(heap[e][6]), count(heap[e][7]),
      format(heap[e][0], 3), count(heap[e][1]), format(heap[e][2], 3)]));
}
function engine() {
  const key = ['buffers','codec','block','payload','operation'].map(val).join('/');
  const row = data.cases[key];
  const series = engines.map((name,i) => {
    const stats = Object.fromEntries(data.fields.map((k,j) => [k,row[i][j]]));
    return [name, format(stats.mib_s) + ' MiB/s', duration(stats.wall_ms), duration(stats.cpu_ms),
      ram(stats.peak_rss_bytes), format(stats.p50_us,2) + ' µs', format(stats.p95_us,2) + ' µs'];
  });
  table('engine-data', ['Engine','Throughput','Wall time','CPU time','Peak RAM','p50','p95'], series);
  const m = data.metadata, s = data.summary[val('buffers')];
  const ratio = row[2] ? format(row[3] / row[2], 2) + '×' : 'all sparse blocks';
  el('method').textContent = 'Both engines encoded ' + amount(row[3]) + ' into ' + amount(row[2]) + ' (' + ratio +
    ') before storage metadata. Each process ran ' + count(m.operations) + ' requests of ' + count(row[4]) +
    ' bytes. Medians across ' + m.rounds + ' alternating pairs. Peak RAM includes fixture and reference buffers. ' +
    'For this buffer strategy across all conditions, Blood relative to Rust was ' +
    pct(s.wall,2) + ' in elapsed time, ' + pct(s.cpu,2) + ' in CPU time and ' + pct(s.peak_rss,2) +
    ' in peak RAM. Each condition contributes one median of its paired changes. These in-memory tests exclude filesystem work.';
  const options = {compressed_read:'Compressed read', read:'Raw read', write:'Full write', partial_write:'Partial write'};
  if (val('codec') === 'raw') delete options.compressed_read;
  choices('probe', options, val('probe'));
  probe();
}
function tools() {
  table('gui', ['App','Executable','Launch','Launch CPU','Idle CPU / s','Idle RSS'], engines.map(e => {
    const g = data.gui[e];
    return [e,amount(g.executable_bytes),duration(g.startup_ms),duration(g.startup_cpu_ms),
      duration(g.idle_cpu_ms_per_s),ram(g.idle_rss_bytes)];
  }));
  el('gui-scope').textContent = 'Medians from ' + data.gui.rounds + ' alternating launches of each hidden app. ' +
    'Launch ends at the macOS finish-launching signal. Idle CPU and resident RAM cover the UI alone, with no mounted volume or open preview.';
  const a = data.allocations;
  el('allocations').textContent = count(a.calls) + ' heap calls and ' + count(a.maps) +
    ' memory mappings were observed in ' + count(a.operations) +
    ' warmed engine operations with reusable buffers. Both apps use this path. The probe below also measures fresh buffers.';
  table('heap-totals', ['Buffers','Engine','Cases','Setup calls','First calls','First maps','Warm operations','Warm calls','Warm bytes'],
    ['reuse', 'request'].flatMap(policy => engines.map(engine => {
      const c = a.totals[policy][engine];
      return [policy === 'reuse' ? 'Reused' : 'Fresh per call', names[engine], count(c.cases),
        count(c.setup_calls), count(c.first_calls), count(c.first_maps),
        count(c.warm_ops), count(c.warm_calls), count(c.warm_bytes)];
    })));
  const mounted = Object.keys(data.workloads).filter(k => engines.every(e =>
    data.workloads[k][e].helper.heap_bytes_in_use != null));
  table('helper-heap', ['Workload','Blood live','Rust live','Blood blocks','Rust blocks','Blood peak RSS','Rust peak RSS'],
    mounted.map(k => {
      const row = engines.map(e => data.workloads[k][e].helper);
      return [labels[k], ...row.map(t => ram(t.heap_bytes_in_use)), ...row.map(t => count(t.heap_blocks_in_use)),
        ...row.map(t => ram(t.peak_rss_bytes))];
    }));
  table('toolchains', ['Engine','Code lines','Characters','CLI size','Clean build','CPU','Peak RAM','Unchanged'], engines.map(e => {
    const t = data.tools[e];
    return [e, count(t.code_lines), count(t.trimmed_characters), amount(t.helper_bytes),
      duration(t.fresh_median.wall_ms), duration(t.fresh_median.cpu_ms), ram(t.fresh_median.peak_rss_bytes),
      duration(t.unchanged_median.wall_ms)];
  }));
  el('tool-method').textContent = 'Production engine source excludes tests, comments and blank lines. Characters exclude indentation. ' +
    'Rust includes explicit checks around native memory access. Both use the same C storage, Swift UI and Apple codecs. ' +
    'Each library has ' + data.tool_rounds + ' clean builds in fresh directories with two jobs. CPU and peak resident memory are the clean build command’s wait4 statistics. ' +
    'Compiler versions are ' + engines.map(e => data.tools[e].compiler).join(' and ') + '.';
  table('footprint', ['Engine','App','Icon','Helper','Machine code','Static library'], engines.map(e => {
    const t = data.tools[e];
    return [e, ...[t.app_bytes,t.icon_bytes,t.helper_bytes,t.helper_text_bytes,t.archive_bytes].map(amount)];
  }));
  table('structure', ['Engine','Functions','Decisions','Median per function','Most decisions','Longest function'], engines.map(e => {
    const t = data.tools[e], top = t.most_decisions, large = t.longest_function;
    return [e, t.functions, t.decisions.decisions, t.median_decisions,
      top + ' (' + t.breakdown[top].decisions + ')', large + ' (' + t.breakdown[large].lines + ' lines)'];
  }));
  el('branch-method').textContent = 'The apps also share ' + count(data.shared.Swift) + ' Swift and ' +
    count(data.shared.C) + ' C and header lines. Rust concentrates reads, writes and error propagation in transfer. ' +
    'Blood uses separate read and write loops. Both import ' + count(data.tools.rust.imports) +
    ' functions and expose ' + count(data.tools.rust.exports) + ' operations to C. ' +
    'Decision counts describe control flow. They cannot predict defects or development time.';
  table('functions',['Function','Lines','Decisions','Conditions','Loops','Match choices','Short circuits','? and let … else'],
    engines.flatMap(e => Object.entries(data.tools[e].breakdown).map(([fn,f]) =>
      [names[e] + ' · ' + fn, f.lines, f.decisions, f.conditions, f.loops, f.match_choices, f.short_circuit,
        f.propagation + f.let_else])));
}
function files() {
  const media = {h264:'H.264 video',png:'PNG',jpeg:'JPEG',deflated_assets:'ZIP of assets',rgb:'Raw RGB'};
  table('media',['Fixture','Native APFS','Blood','Blood saved','Rust','Rust saved'],
    Object.entries(data.media).map(([k, row]) =>
      [media[k], amount(row.native), ...engines.flatMap(e => [amount(row[e]), pct(-delta(row[e], row.native))])]));
  const countCopies = data.corpus.blood.length - 3;
  table('corpus', ['Stage','Files','File lengths','Blood','Rust'], data.corpus.blood.map((s,i) => [
    i >= countCopies ? ['Replaced files','Deleted one set','Compacted'][i - countCopies] :
      count(i + 1) + (i ? ' sets' : ' set'), count(s.files), amount(s.logical_bytes),
    ...engines.map(e => amount(data.corpus[e][i].physical_bytes))]));
  const {writer, reader, steps, final, write_peak, read_peak, seconds} = data.scale;
  const end = steps[steps.length - 1];
  el('scale-context').textContent = names[writer] + ' wrote ' + amount(end.logical_bytes) + ' across ' +
    count(end.files) + ' files. After ejecting, ' + names[reader] + ' verified the store, remounted it and ' +
    'checked every file against a reference hash. These are repeated copies of the same files. ' +
    'Independent builds can use much more space.';
  choices('sets', Object.fromEntries(steps.map((s, i) => [i + 1, count(i + 1) + ' · ' +
    amount(s.logical_bytes)])), steps.length);
  function showStep() {
    const row = steps[Number(val('sets')) - 1];
    el('scale').textContent = count(row.files) + ' files used ' + amount(row.physical_bytes) +
      ' on the host at checkpoint (' + format(row.logical_bytes / row.physical_bytes, 2) + '×).';
  }
  el('sets').addEventListener('change', showStep);
  showStep();
  el('scale-memory').textContent = 'Peak helper memory was ' + ram(write_peak) + ' while writing and ' +
    ram(read_peak) + ' during the second readback. The final store used ' + amount(final) +
    ' after eject. Creation through final verification took ' + format(seconds / 60) + ' minutes.';
}
function safety() {
  const metrics = {
    io:'injected storage faults and interruptions passed across both engines',
    io_crash:'abrupt process exits within that matrix',
    random_steps:'random steps against an independent byte model',
    crashes:'direct storage worker terminations at controlled write boundaries',
    mutations:'mounted file operations compared with native APFS',
    tree_checks:'full filesystem comparisons in the mounted file tests',
    sparse_windows:'sample windows checked around large offsets in a 180 GB sparse file',
    commands:'real Cargo and Go builds through the bundled helpers',
    rule_builds:'of these builds chose their cache by folder rule',
    rule_choices:'routing checks including native exclusions, offline and ambiguous destinations',
    cargo_launches:'additional Cargo commands across placement modes, including edits after remount',
    cargo_failures:'deliberate compiler failures that preserved a runnable previous version',
    package_commands:'build commands through the compiled package launcher',
    package_refusals:'unsafe or conflicting package launches rejected',
    client_kills:'SQLite clients interrupted in WAL and rollback-journal modes',
    db_checks:'database integrity checks during client recovery',
    handoffs:'volume handoffs between Blood and Rust', exports:'recovery exports opened independently',
    lifecycles:'mounted lifecycle groups', simulated_ejects:'simulated eject scenarios',
    abi_edits:'randomized writes through the engine interface', decoder_errors:'injected decoder errors',
    digest_errors:'checksum tamper cases'
  };
  if (data.tests.fallback_configs) {
    metrics.fallback_configs = 'engine, codec and sharing combinations with injected compression failures';
    metrics.fallback_reopens = 'close and reopen checks of the resulting data';
  }
  if (data.tests.write_configs) {
    metrics.guarded_writes = 'writes from read-only buffers followed by full image comparisons';
    metrics.aborted_writes = 'failed requests rolled back while preserving pending data';
    metrics.write_reopens = 'guarded write reopens checked against all expected bytes';
  }
  if (data.tests.reuse_configs) {
    metrics.reuse_images = 'full image comparisons for reuse and rollback';
    metrics.rejected_candidates = 'damaged reuse candidates rejected without changing data';
    metrics.task_checks = 'multi-batch requests with one transport task each';
  }
  if (data.tests.range_configs) {
    metrics.read_ranges = 'read ranges checked against original bytes with guards at both ends';
    metrics.rejected_reads = 'reads rejected after altered, missing or incorrectly decoded records';
  }
  if (data.tests.codec_rejections) {
    metrics.codec_rejections = 'rejected encodings replaced with verified original bytes in the LZMesh replay';
    metrics.replay_mounts = 'mounts of the replay volumes across Rust and Blood';
    metrics.replay_partial_writes = 'one-byte updates checked in the replay after remount';
  }
  const dl = node('dl');
  Object.entries(metrics).forEach(([key,text]) => {
    const group = node('div');
    group.append(node('dt', text), node('dd', count(data.tests[key])));
    dl.append(group);
  });
  el('checks').append(dl);
}
el('machine').textContent = data.host.chip + ' · ' + count(data.host.memory_bytes / 2 ** 30) +
  ' GiB · macOS ' + data.metadata.macos;
for (const button of document.querySelectorAll('nav button')) {
  button.addEventListener('click', () => {
    for (const tab of document.querySelectorAll('nav button')) {
      tab.setAttribute('aria-pressed', String(tab === button));
      el(tab.getAttribute('aria-controls')).hidden = tab !== button;
    }
  });
}
choices('task', labels, 'otto');
choices('codec', {lzbitmap:'LZBITMAP',lz4:'LZ4',lzfse:'LZFSE',lzmesh:'LZMesh',lzraven:'LZRaven',raw:'Raw'}, 'lzbitmap');
choices('block', {4:'4 KiB',8:'8 KiB',16:'16 KiB',32:'32 KiB',64:'64 KiB',128:'128 KiB'}, '64');
choices('payload', {file:'Otto binary',compressible:'Repetitive',duplicate:'Duplicates',entropy:'Random',zero:'Zero'}, 'file');
choices('operation', {seq_read:'Sequential read',seq_write:'Sequential write',random_read:'Random read',
  random_write:'Random write',partial_write:'Partial write',hot_read:'Hot read',hot_write:'Hot write'}, 'seq_read');
el('task').addEventListener('change', selectTask);
el('phase').addEventListener('change', daily);
el('stage').addEventListener('change', daily);
el('capacity').addEventListener('input', projection);
el('probe').addEventListener('change', probe);
for (const id of ['buffers','codec','block','payload','operation']) el(id).addEventListener('change', engine);
selectTask();
if (data.go_tools) goTools(data.go_tools);
if (data.native_apfs) nativeCaches(data.native_apfs);
renderDensity(data);
renderTypeSweep(data);
renderMix(data);
renderSharing(data);
renderExperiments(data);
renderBuildSpeed(data.performance);
if (data.live_read) renderLiveRead(data);
tools();
engine();
files();
safety();
