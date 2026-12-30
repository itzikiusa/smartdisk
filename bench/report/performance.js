'use strict';
// Scale all samples within each matched trial. The control and candidate must
// always come from the same schedule, even when both engines use one codec.
function estimateBuildDay(trials, counts, clock) {
  if (counts.length !== 3 || !counts.every(n => Number.isSafeInteger(n) && n >= 0) || !counts.some(Boolean)) {
    throw new RangeError('Enter whole numbers of zero or more and include at least one build.');
  }
  const [cold, edit, warm] = counts;
  const mean = numbers => numbers.reduce((sum, n) => sum + n, 0) / numbers.length;
  const wait = c => cold * c.cold_s + edit * mean(c[clock + 'edit_times']) + warm * mean(c.warm_times);
  const rows = [];
  for (const trial of trials) {
    if (trial.helper_identity !== 'App helper') continue;
    const native = wait(trial.cases[0]);
    for (const c of trial.cases.slice(1)) {
      if (!['volume', 'package', 'active'].includes(c.mode)) continue;
      const seconds = wait(c);
      rows.push({trial, placement:c, native, seconds, within:seconds <= native * 1.05});
    }
  }
  return rows;
}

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
    // Match the runner's inclusive 1.05 ratio at the floating-point boundary.
    const withinBudget = value => value <= 100 * (1.05 - 1);
    function matchedEdits(group, clock) {
      const rows = group.cases.slice(1);
      const target = Number(val('workflow-goal'));
      const metric = val('workflow-budget');
      const label = {total_pct:'total wait', delta_pct:'median edit', high_pct:'worst edit'}[metric];
      const score = c => c[clock + metric];
      const meetsTime = c => metric === 'high_pct' ? c[clock + 'within'] === group.edits : withinBudget(score(c));
      const met = rows.filter(c => meetsTime(c) && c.ratio > 1 && c.ratio >= target);
      const answer = el('workflow-answer');
      if (met.length) {
        const top = met.reduce((a, b) => a.ratio >= b.ratio ? a : b);
        answer.textContent = top.name + ' achieved ' + ratio(top.ratio) + ' at ' +
          pct(score(top)) + ' for the ' + label + '. ' +
          top[clock + 'within'] + ' of ' + group.edits + ' edits met the 5% budget.';
      } else {
        const best = rows.reduce((a, b) => score(a) <= score(b) ? a : b);
        answer.textContent = 'No placement in this trial met both targets. ' +
          'The best ' + label + ' was ' + pct(score(best)) + ' with ' + best.name +
          ' at ' + ratio(best.ratio) + '.';
      }
      const values = rows.flatMap(c => c[clock + 'changes_pct']);
      const lo = Math.floor((Math.min(-5, ...values) - 2) / 5) * 5;
      const hi = Math.ceil((Math.max(10, ...values) + 2) / 5) * 5;
      const position = x => 100 * (x - lo) / (hi - lo) + '%';
      const plot = node('div', undefined, 'edit-plot');
      plot.style.setProperty('--zero', position(0));
      plot.style.setProperty('--limit', position(5));
      const scale = node('div', undefined, 'edit-scale');
      scale.append(node('span', pct(lo, 0)), node('span', pct(hi, 0)));
      plot.append(node('span', 'Change'), scale, node('strong', 'Median'));
      for (const c of rows) {
        const bar = node('div', undefined, 'edit-range');
        bar.setAttribute('aria-hidden', 'true');
        c[clock + 'changes_pct'].forEach((value, i) => {
          const dot = node('span', undefined, 'edit-point ' + (withinBudget(value) ? 'good' : 'cost'));
          dot.title = 'Edit ' + (i + 1) + ' · ' + pct(value);
          dot.style.left = position(value);
          dot.style.top = (20 + 60 * i / Math.max(1, group.edits - 1)) + '%';
          bar.append(dot);
        });
        plot.append(node('span', c.name), bar, node('strong', pct(c[clock + 'delta_pct'])));
      }
      el('workflow-plot').replaceChildren(plot);
      table('workflow-totals', ['Placement','Total wait','vs native','Slowest edit','Slowest cache hit'],
        group.cases.map(c => [c.name, fromSeconds(c[clock + 'total_s']),
          c.mode === 'native' ? '—' : pct(c[clock + 'total_pct']),
          fromSeconds(Math.max(...c[clock + 'edit_times'])), fromSeconds(Math.max(...c.warm_times))]));
      table('workflow-samples', ['Edit', ...group.cases.map(c => c.name)], Array.from({length:group.edits}, (_, i) =>
        [String(i + 1), ...group.cases.map(c => fromSeconds(c[clock + 'edit_times'][i]) +
          (c.mode === 'native' ? '' : ' (' + pct(c[clock + 'changes_pct'][i]) + ')'))]));
      table('workflow-slowest', ['Placement','Edit','Wait','Same edit on APFS','Reads','Writes','Reading','Helper CPU'],
        rows.map(c => {
          const times = c[clock + 'edit_times'];
          const i = times.indexOf(Math.max(...times));
          const h = c.helper.per_edit[i];
          return [c.name, String(i + 1), fromSeconds(times[i]), fromSeconds(group.cases[0].edit_times[i]),
            amount(h.read_bytes), amount(h.written_bytes), h.read_ns == null ? '—' : duration(h.read_ns / 1e6),
            duration(h.cpu_ms)];
        }));
      for (const [i, tr] of Array.from(el('workflow-times').querySelectorAll('tbody tr')).entries()) {
        if (met.includes(group.cases[i])) tr.classList.add('win');
      }
    }
    const runs = report.commands.map((g, i) => ({...g, label:[
      g.helper_identity, names[g.config.engine], g.variant || ('Trial ' + (i + 1)), g.config.codec.toUpperCase(), g.config.block_bytes / 1024 + ' KiB',
      'dedup ' + (g.config.shared_blocks ? 'on' : 'off'), g.rustc.split(' ')[1],
      g.edit_order + ' edits', 'strip ' + g.strip
    ].join(' · ')}));
    // Open a measured app configuration first, keeping every earlier control available.
    let preferred = runs.findIndex(r => r.helper_identity === 'App helper' && r.shared_control);
    if (preferred < 0) preferred = runs.findIndex(r => r.helper_identity === 'App helper' && r.cases.some(c => c.mode === 'active'));
    if (preferred > 0) runs.unshift(...runs.splice(preferred, 1));
    const inputs = ['day-cold', 'day-edit', 'day-warm'].map(el);
    function buildDay() {
      const error = el('day-error');
      error.textContent = '';
      for (const field of inputs) field.removeAttribute('aria-invalid');
      let rows;
      try {
        rows = estimateBuildDay(runs, inputs.map(field => field.valueAsNumber), val('workflow-clock'));
      } catch (e) {
        if (!(e instanceof RangeError)) throw e;
        for (const field of inputs) field.setAttribute('aria-invalid', 'true');
        error.textContent = e.message;
        el('day-estimate').replaceChildren();
        return;
      }
      el('build-day').hidden = !rows.length;
      const time = s => s >= 60 ? format(s / 60, 2) + ' min' : fromSeconds(s);
      table('day-estimate', ['App and placement','Schedule','Native','Estimated','vs native','Within 5%','Space'],
        rows.map(({trial, placement, native, seconds, within}) => {
          const cfg = trial.config;
          const label = [names[cfg.engine], placement.name, cfg.codec.toUpperCase() + ' ' +
            cfg.block_bytes / 1024 + ' KiB', cfg.shared_blocks ? 'sharing on' : 'sharing off'].join(' · ');
          return [label, trial.shared_control ? 'Shared control' : trial.edit_order, time(native), time(seconds), pct(delta(seconds, native)),
            within ? 'Yes' : 'No', ratio(placement.ratio)];
        }));
    }
    for (const field of inputs) field.addEventListener('input', buildDay);
    el('workflow-clock').addEventListener('change', buildDay);
    buildDay();
    function workflow() {
      const group = runs[val('workflow-trial')];
      const clock = val('workflow-clock');
      table('workflow-times', ['Placement','First use','After edit','Edit vs native','Within 5%','Unchanged','Total vs native','Host retained','Gain'],
        group.cases.map(c => [c.name, fromSeconds(c.cold_s), fromSeconds(c[clock + 'edit_s']),
          c.mode === 'native' ? '—' : pct(c[clock + 'delta_pct']),
          c.mode === 'native' ? '—' : c[clock + 'within'] + '/' + group.edits,
          fromSeconds(c.warm_s), c.mode === 'native' ? '—' : pct(c[clock + 'total_pct']),
          amount(c.edited.host_bytes), ratio(c.ratio)]));
      matchedEdits(group, clock);
      table('workflow-cost', ['Placement','Command CPU','Helper CPU','Helper peak RSS','Helper writes','Native retained','Extra check'],
        group.cases.map(c => [c.name, fromSeconds(c.cpu_s), c.helper ? fromSeconds(c.helper.cpu_s) : '—',
          c.helper ? ram(c.helper.peak_rss_bytes) : '—', c.helper ? amount(c.helper.written_bytes) : '—',
          c.mode === 'native' ? amount(c.edited.host_bytes) : amount(c.edited.native_bytes),
          c.external_s == null ? '—' : fromSeconds(c.external_s)]));
      const asSeconds = value => value == null ? '—' : fromSeconds(value);
      table('workflow-io', ['Placement','Helper reads','Read range','Reading','Encoding','Commit','Checkpoint'],
        group.cases.filter(c => c.helper).map(c => {
          const h = c.helper;
          return [c.name, amount(h.read_bytes), amount(h.min_read_bytes) + ' to ' + amount(h.max_read_bytes),
            ...['read','codec_dispatch','commit','checkpoint'].map(k => h.parts_ns ? asTime(h.parts_ns[k] / 1e6) : '—')];
        }));
      table('workflow-breakdown', ['Placement','Launcher init','First command','Edit change range','Cargo','Automatic check','Other launcher time','After reopen'],
        group.cases.map(c => [c.name, asSeconds(c.init_s), fromSeconds(c.first_build_s), c.mode === 'native' ? '—' :
          pct(c[clock + 'low_pct']) + ' to ' + pct(c[clock + 'high_pct']),
          asSeconds(c.cargo_s), c.builtin_verified ? 'Included' : asSeconds(c.included_s),
          asSeconds(c.overhead_s), fromSeconds(c.after_reopen_s)]));
      const staged = group.cases.find(c => c.mode === 'compressed-final');
      const scratch = el('workflow-staging');
      scratch.hidden = !staged;
      scratch.textContent = !staged ? '' : staged.native_peak_bytes == null ?
        'Changed ranges used temporary native space. This trial lacks scratch and patch measurements.' :
        'Changed ranges staged a sampled peak of ' + amount(staged.native_peak_bytes) +
        ' of native files by logical size across all builds. Median edit writes to the clone were ' +
        amount(staged.changed_bytes) + '. The median patch took ' + fromSeconds(staged.patch_s) + ' within Cargo.';
      const hasOptionalCheck = group.cases.some(c => c.external_s != null);
      const origin = group.helper_identity === 'App helper' ? 'The helper matches the app executable. ' :
        group.helper_identity === 'Different helper' ? 'This trial used a different helper executable. ' :
          'This trial cannot establish an exact helper match. ';
      const comparison = group.shared_control ?
        'Both engines and both codecs ran against this same native control in one rotation. ' : '';
      el('workflow-note').textContent = origin + comparison + group.edits + ' ' + group.edit_mode + ' edits with ' + group.jobs +
        ' jobs and incremental builds ' + (group.incremental ? 'on' : 'off') +
        (group.edit_order === 'consecutive' ?
          '. Each checkout completed every edit before switching, starting with native APFS. Changing load can skew this comparison. ' :
          '. Build order rotated between edits. ') +
        'First use includes launcher initialization and the first build. All command times include automatic checks. ' +
        (hasOptionalCheck ? (clock ? 'Only the edit comparison adds the independent package check. ' :
          'The independent package check is separate. ') : 'This trial has no optional package check. ') +
        'Percentages compare matched edits. Host space is measured after restoring the source, before tests.';
    }
    el('workflow-clock').addEventListener('change', workflow);
    el('workflow-budget').addEventListener('change', workflow);
    el('workflow-goal').addEventListener('change', workflow);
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
      table('paired-transfer', ['Setup','Binary','Patched bytes','Patch time','Check after sync','Peak temp','Temp left'],
        updates.map(c => [display(c), amount(c.binary_bytes), amount(c.delta.changed_bytes),
          duration(c.delta.patch_ns / 1e6), duration(c.delta.post_sync_verify_ns / 1e6),
          amount(c.delta.native_peak_allocated_bytes),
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
    const local = group.sides.native.points[index];
    const tally = (name, value) => name === 'native' ? '—' : value + '/' + (index + 1);
    table('tree-budget', ['Storage','Clean within 5%','Unchanged within 5%','Reopened within 5%','Total wait','vs native'],
      costs.map(([name, r]) => [name, tally(name, r.within_5pct.cold), tally(name, r.within_5pct.warm),
        tally(name, r.within_5pct.reopen), fromSeconds(r.total_seconds),
        name === 'native' ? '—' : pct(r.total_delta_pct)]));
    table('tree-cpu', ['Storage','Clean wait','Clean CPU','Unchanged CPU','Reopened CPU','Helper CPU','Helper peak RSS'],
      costs.map(([name, r]) => [name, fromSeconds(r.cold_seconds), fromSeconds(r.cold_cpu_seconds),
        fromSeconds(r.warm_cpu_seconds), fromSeconds(r.reopen_cpu_seconds),
        name === 'native' ? '—' : fromSeconds(r.helper_cpu_seconds),
        name === 'native' ? '—' : ram(r.helper_peak_rss_bytes)]));
    if (index > 0 && local.matched_bytes != null) {
      el('tree-note').textContent += ' In the native control, ' + format(local.matched_files, 0) +
        ' nonempty files matched the size and SHA-256 of a file in an earlier checkout. That covers ' +
        amount(local.matched_bytes) + ' (' + format(100 * local.matched_bytes / local.logical_bytes) +
        '% of logical output). Those bytes can already share space.';
    }
  }
  el('tree-count').addEventListener('change', trees);
  selectRun('tree-run', groups, 'name', () => {
    const n = groups[val('tree-run')].trees;
    choices('tree-count', Object.fromEntries(Array.from({length:n}, (_, i) => [i + 1, String(i + 1)])), n);
    trees();
  });

  const tuning = report.tuning;
  if (report.read_tuning?.length) {
    selectRun('read-variant', report.read_tuning, 'name', () => {
      const group = report.read_tuning[val('read-variant')];
      table('read-cost', ['Transfer · read-ahead · decoder','Scattered','p95 per touch','Virtual reads','Scan','Repeat','Separate scan','Helper CPU','Peak RAM'],
        group.cases.map(c => [c.label, duration(c.scattered_ms), format(c.p95_us, 2) + ' µs',
          c.read_bytes == null ? '—' : amount(c.read_bytes), duration(c.full_ms), duration(c.repeat_ms),
          asTime(c.independent_ms), asTime(c.helper_cpu_ms), c.peak_rss_bytes == null ? '—' : ram(c.peak_rss_bytes)]));
      el('read-note').textContent = 'Medians of ' + group.trials + ' trials per setting on ' +
        amount(tuning.logical_bytes) + '. The scattered pass touches 4,096 regions of 16 KiB after remount, ' +
        'then scans the file twice. Native APFS reopens the file. Virtual reads include prefetch and metadata ' +
        'during the scattered pass. CPU and peak RAM cover the Rust helper through the mixed read stages. ' +
        'The separate scan, where shown, runs before any random reads on a fresh remount.';
    });
  } else el('read-tuning').remove();
  selectRun('rewrite-run', tuning.groups, 'name', () => {
    const group = tuning.groups[val('rewrite-run')];
    table('rewrite-cost', ['Variant','First write','Replace','Checkpoint','Helper CPU','Peak RAM','Final disk'],
      group.cases.map(c => [c.label, duration(c.seed_ms), duration(c.edit_ms), asTime(c.checkpoint_ms),
        asTime(c.helper_cpu_ms), c.peak_rss_mib == null ? '—' : format(c.peak_rss_mib) + ' MiB', amount(c.final_mb * 1e6)]));
    el('rewrite-note').textContent = 'Each replacement rewrites a ' + amount(tuning.logical_bytes) +
      ' artifact with eight changed bytes. Each row includes ' + group.trials + ' fresh trial(s) of ' +
      group.edits_per_trial + ' edits each. The compiler stays out of this test. ' +
      'Final disk use counts the entire backing store or the single live file on native APFS.';
    const hasReuse = group.cases.some(c => c.io?.reuse_checks != null);
    table('rewrite-io', ['Variant','Writes','Commits',...(hasReuse ? ['Matches / checked'] : []),
      'Codec + scheduling','Store','Commit','Read'],
      group.cases.filter(c => c.io).map(c => [c.label, count(c.io.writes), count(c.io.commits),
        ...(hasReuse ? [c.io.reuse_checks == null ? '—' : count(c.io.reused_blocks) + ' / ' + count(c.io.reuse_checks)] : []),
        ...['codec_dispatch','save','commit','read'].map(key => asTime(c.backend_ms?.[key]))]));
  });
}
