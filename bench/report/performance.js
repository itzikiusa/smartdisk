'use strict';
function renderBuildSpeed(report) {
  if (!report) {
    el('speed-tab').remove();
    el('speed').remove();
    return;
  }
  el('speed-tab').hidden = false;
  const fromSeconds = n => duration(n * 1000);
  const ratio = n => format(n, 2) + '×';
  const asTime = n => n == null ? '—' : duration(n);
  const display = row => row.label === 'native' ? 'Native APFS' : row.label.replaceAll('_', ' ');
  const layouts = {'ordinary':'Regular', 'native-binary':'Native final', 'delta-link':'Changed ranges'};
  function selectRun(id, items, field, update) {
    choices(id, Object.fromEntries(items.map((item, i) => [i, item[field]])), 0);
    el(id).addEventListener('change', update);
    update();
  }

  if (report.commands?.length) {
    const runs = report.commands.map(g => ({...g, label:[
      names[g.config.engine], g.config.codec.toUpperCase(), g.config.block_bytes / 1024 + ' KiB',
      g.rustc.split(' ')[1], g.edit_mode + ' edits', 'strip ' + g.strip
    ].join(' · ')}));
    function workflow() {
      const group = runs[val('workflow-trial')];
      const clock = val('workflow-clock');
      table('workflow-times', ['Placement','Clean','After edit','vs native','Within 5%','Unchanged','Host','Gain'],
        group.cases.map(c => [c.name, fromSeconds(c.cold_s), fromSeconds(c[clock + 'edit_s']),
          c.mode === 'native' ? '—' : pct(c[clock + 'delta_pct']),
          c.mode === 'native' ? '—' : c[clock + 'within'] + '/' + group.edits,
          fromSeconds(c.warm_s), amount(c.edited.host_bytes), ratio(c.ratio)]));
      table('workflow-cost', ['Placement','Command CPU','Helper CPU','Helper peak','Helper writes','Native part','Extra check'],
        group.cases.map(c => [c.name, fromSeconds(c.cpu_s), c.helper ? fromSeconds(c.helper.cpu_s) : '—',
          c.helper ? ram(c.helper.peak_rss_bytes) : '—', c.helper ? amount(c.helper.written_bytes) : '—',
          c.mode === 'native' ? amount(c.edited.host_bytes) : amount(c.edited.native_bytes),
          c.external_s == null ? '—' : fromSeconds(c.external_s)]));
      const asSeconds = value => value == null ? '—' : fromSeconds(value);
      table('workflow-breakdown', ['Placement','Change range','Cargo','Automatic check','Other launcher time','After reopen'],
        group.cases.map(c => [c.name, c.mode === 'native' ? '—' :
          pct(c[clock + 'low_pct']) + ' to ' + pct(c[clock + 'high_pct']),
          asSeconds(c.cargo_s), asSeconds(c.included_s), asSeconds(c.overhead_s), fromSeconds(c.after_reopen_s)]));
      el('workflow-note').textContent = group.edits + ' interleaved edits with ' + group.jobs +
        ' jobs. Timers include startup and all automatic checks. ' +
        (clock ? 'The edited build also includes the optional native package check. ' :
          'The optional native package check is separate. ') +
        'Percentages compare matched edits. The harness ran each executable and checked the output trees after reopening.';
    }
    el('workflow-clock').addEventListener('change', workflow);
    selectRun('workflow-trial', runs, 'label', workflow);
  } else el('workflow').remove();

  const paired = report.paired.runs;
  function edits() {
    const {cases, settings} = paired[val('paired-run')];
    const clock = val('paired-clock');
    const eligible = cases.map(c => c.engine !== 'native' && c[clock + 'delta_pct'] <= 5 &&
      c.storage.tested.ratio >= Number(val('paired-goal')));
    const winners = cases.filter((_, i) => eligible[i]);
    el('paired-answer').textContent = winners.length ?
      'Within 5% median overhead and meeting the space target — ' + winners.map(display).join(', ') + '.' :
      'No compressed configuration met both the space target and the 5% median time budget in this trial.';
    table('paired-times', ['Setup','Final output','After edit','vs native','Within 5%','No changes','Host','Space'],
      cases.map(c => [display(c), layouts[c.layout], fromSeconds(c[clock + 'edit_s']),
        c.label === 'native' ? '—' : pct(c[clock + 'delta_pct']),
        c.label === 'native' ? '—' : c[clock + 'within_5pct'] + '/' + settings.edits, fromSeconds(c[clock + 'warm_s']),
        amount(c.storage.tested.host_bytes), ratio(c.storage.tested.ratio)]));
    for (const [i, row] of Array.from(el('paired-times').querySelectorAll('tbody tr')).entries()) {
      if (eligible[i]) row.classList.add('win');
    }
    const policy = settings.codec ? settings.codec.toUpperCase() + ', ' + settings.block_bytes / 1024 +
      ' KiB blocks, sharing ' + (settings.shared_blocks ? 'on' : 'off') + '. ' : '';
    el('paired-method').textContent = (clock ? 'Includes separate output checks. ' : 'Excludes separate output checks. ') +
      'Launcher startup and benchmark probes are excluded. ' + policy +
      (settings.edit_mode === 'tag' ? 'Small tag edits. ' : 'Synthetic edits of varying code size. ') +
      'Strip mode ' + settings.strip + '. Time changes are medians of same-edit percentages. ' +
      'The count includes faster builds. Space compares host allocations after testing, including any native final output.';
    table('paired-cost', ['Setup','Compiler CPU','Helper CPU','Helper peak RAM','Helper writes','Extra check'],
      cases.map(c => [display(c), fromSeconds(c.cpu_s), c.helper ? fromSeconds(c.helper.cpu_s) : '—',
        c.helper ? ram(c.helper.peak_rss_bytes) : '—', c.helper ? amount(c.helper.written_bytes) : '—',
        c.wrapper_verify_s == null ? '—' : fromSeconds(c.wrapper_verify_s)]));
    const updates = cases.filter(c => c.delta);
    if (updates.length) {
      table('paired-transfer', ['Setup','Binary','Patched bytes','Patch time','Peak temp','Temp left'],
        updates.map(c => [display(c), amount(c.binary_bytes), amount(c.delta.changed_bytes),
          duration(c.delta.patch_ns / 1e6), amount(c.delta.native_peak_allocated_bytes),
          amount(c.delta.native_final_bytes)]));
    } else el('paired-transfer').replaceChildren();
  }
  el('paired-goal').addEventListener('change', edits);
  el('paired-clock').addEventListener('change', edits);
  selectRun('paired-run', paired, 'label', edits);

  const groups = report.trees.groups;
  function trees() {
    const group = groups[val('tree-run')];
    const index = Number(val('tree-count')) - 1;
    const costs = Object.entries(group.sides).map(([k, item]) => [k, item.points[index]]);
    table('tree-storage', ['Storage','Host total','Space','Saved','Clean build','Unchanged','Reopened'],
      costs.map(([name, r]) => [name, amount(r.host_bytes), ratio(r.native_per_host),
        amount(r.saved_bytes), fromSeconds(r.cold_seconds), fromSeconds(r.warm_seconds),
        r.reopen_seconds == null ? '—' : fromSeconds(r.reopen_seconds)]));
    el('tree-note').textContent = 'Independent builds of the same revision with one distinct tag per checkout. ' +
      'Space includes all checkouts through number ' + (index + 1) +
      '. Timings refer to that checkout alone. Each checkout has separate output folders. ' +
      'Identical blocks can share space on a single volume when sharing is enabled.';
  }
  el('tree-count').addEventListener('change', trees);
  selectRun('tree-run', groups, 'name', () => {
    const n = groups[val('tree-run')].trees;
    choices('tree-count', Object.fromEntries(Array.from({length:n}, (_, i) => [i + 1, String(i + 1)])), n);
    trees();
  });

  const tuning = report.tuning;
  selectRun('rewrite-run', tuning.groups, 'name', () => {
    const group = tuning.groups[val('rewrite-run')];
    table('rewrite-cost', ['Variant','First write','Replace','Checkpoint','Helper CPU','Peak RAM','Final disk'],
      group.cases.map(c => [c.label, duration(c.seed_ms), duration(c.edit_ms), asTime(c.checkpoint_ms),
        asTime(c.helper_cpu_ms), c.peak_rss_mib == null ? '—' : format(c.peak_rss_mib) + ' MiB', amount(c.final_mb * 1e6)]));
    el('rewrite-note').textContent = 'Each replacement rewrites a ' + amount(tuning.logical_bytes) +
      ' artifact with eight changed bytes. Each row includes ' + group.trials + ' fresh trial(s) of ' +
      group.edits_per_trial + ' edits each. The compiler stays out of this test. ' +
      'Final disk use counts the entire backing store or the single live file on native APFS.';
    table('rewrite-io', ['Variant','Writes','Commits','Codec + scheduling','Store','Commit','Read'],
      group.cases.filter(c => c.io).map(c => [c.label, count(c.io.writes), count(c.io.commits),
        ...['codec_dispatch','save','commit','read'].map(key => asTime(c.backend_ms?.[key]))]));
  });
}
