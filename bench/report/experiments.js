// Keep this section within Daily use, so navigating away hides it with the project.
function renderExperiments(data) {
  const parent = document.getElementById('daily');
  const task = document.getElementById('task');
  const section = document.createElement('section');
  section.id = 'experiments';
  section.setAttribute('aria-labelledby', 'experiments-title');
  parent.append(section);

  const sides = ['native', 'blood', 'rust'];
  const names = {native:'Native APFS', blood:'Blood', rust:'Rust'};
  const ms = n => n >= 1000 ? (n / 1000).toFixed(3) + ' s' : n.toFixed(2) + ' ms';
  const space = n => n >= 1e9 ? (n / 1e9).toFixed(2) + ' GB' : (n / 1e6).toFixed(2) + ' MB';
  const percent = (n, base) => {
    if (!base) return '—';
    const diff = 100 * (n / base - 1);
    return (diff > 0 ? '+' : '') + diff.toFixed(1) + '%';
  };
  function add(container, tag, text, style) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (style) element.className = style;
    container.append(element);
    return element;
  }
  function menu(label, options) {
    const holder = add(controls, 'label', label);
    const select = add(holder, 'select');
    for (const [id, name] of Object.entries(options)) select.add(new Option(name, id));
    select.addEventListener('change', update);
    return select;
  }
  function table(container, titles, rows) {
    const grid = add(container, 'table');
    const head = grid.createTHead().insertRow();
    for (const title of titles) add(head, 'th', title).scope = 'col';
    const body = grid.createTBody();
    for (const [label, ...cells] of rows) {
      const row = body.insertRow();
      add(row, 'th', names[label] || label, names[label] && label).scope = 'row';
      cells.forEach((text, i) => { add(row, 'td', text).dataset.label = titles[i + 1]; });
    }
  }
  function compare(values, display) {
    return [...values.map(display), ...values.slice(1).map(x => percent(x, values[0]))];
  }

  const heading = add(section, 'div', undefined, 'heading');
  add(heading, 'h2', 'Two more ways to work on Otto').id = 'experiments-title';
  const trials = add(heading, 'span');
  const controls = add(section, 'div', undefined, 'controls');
  const layout = menu('Experiment', {'check-only':'Cargo check', 'native-binary':'Link on native APFS'});
  layout.id = 'experiment-layout';
  const metric = menu('Time measure', {times:'Elapsed time', compiler_cpu_ms:'Cargo CPU time'});
  metric.id = 'experiment-metric';
  const result = add(section, 'div');
  result.setAttribute('aria-live', 'polite');

  function splitControls(series) {
    const regular = data.workloads?.otto?.native;
    const ordinary = regular?.timings_ms?.edit;
    if (!ordinary) return;
    add(result, 'p', 'Ordinary APFS uses the regular build without the wrapper. Split APFS runs the wrapper ' +
      'with both directories on native storage. Differences between the controls can include trial variation.', 'note');
    const comparisons = [['Ordinary APFS', regular.trials ?? '—', ms(ordinary), '—', '—', '—']];
    for (const side of sides) {
      const row = series[side];
      const label = side === 'native' ? 'Split APFS' : names[side] + ' split';
      comparisons.push([label, row.trials, ms(row.times.edit), percent(row.times.edit, ordinary),
        side === 'native' ? '—' : percent(row.times.edit, series.native.times.edit), ms(row.wrapper_verify_ms.edit)]);
    }
    table(result, ['Rebuild after edit', 'Trials', 'Cargo elapsed', 'vs ordinary APFS', 'vs split APFS',
      'Separate check'], comparisons);
  }

  function splitChecks(series, phases) {
    const checks = add(result, 'details');
    add(checks, 'summary', 'Post-build verification outside the Cargo timer');
    add(checks, 'p', 'Each check starts the verifier, validates the link and hashes the executable and any ' +
      'separate public copy. These medians exclude independent executable probes. Hash reads can warm OS caches.');
    table(checks, ['After command', 'Checks per side', 'Split APFS', 'Blood', 'Rust'],
      Object.entries(phases).map(([id, label]) => [label, series.native.counts[id],
        ...sides.map(s => ms(series[s].wrapper_verify_ms[id]))]));
    add(result, 'p', 'After remount, Cargo reported the executable as fresh. The benchmark verified and ran ' +
      'it before and after this extra build, with no new link generation. The three timings are separate. ' +
      'Native APFS has no remount step.', 'note');
    table(result, ['After remount', 'Reused', 'Check before', 'Cargo elapsed', 'Check after'], sides.slice(1).map(s => {
      const probe = series[s].reopen_reuse;
      return [s, probe.count + ' of ' + series[s].trials, ms(probe.before_ms), ms(probe.cargo_ms), ms(probe.after_ms)];
    }));
  }

  function update() {
    result.replaceChildren();
    const split = layout.value === 'native-binary';
    const series = data.experiments[layout.value];
    const control = series.native;
    const n = control.trials;
    trials.textContent = n + (split ? ' split' : '') + (n === 1 ? ' trial' : ' trials') + ' per side · medians';
    add(result, 'p', split ?
      'The wrapper links the executable on native APFS. Only the intermediate directory moves to SmartDisk. ' +
      'Cargo elapsed time includes wrapper startup and staging. Post-build verification has a separate timer. ' +
      'Each split run passed ' +
      control.tests + ' core tests.' :
      'Cargo checks the compiler cache after each edit, unchanged repeat, deliberate error and correction. ' +
      'Each error had to match the expected diagnostic. Both mounted caches also passed a separate check ' +
      'after remount. This workflow produces no runnable executable.');
    if (split) splitControls(series);
    const phases = split ?
      {cold:'Clean build', unchanged:'Unchanged build', edit:'Rebuild after edit', warm:'Unchanged after edit',
        restore:'After restore', 'core-tests':'Core tests'} :
      {cold:'First check', edit:'Check after edit', warm:'Unchanged check', diagnostic:'Expected error',
        correct:'After correction', restore:'After restore'};
    const stages = split ? {built:'Clean build', edited:'After restore', tested:'After tests'} :
      {built:'First check', tested:'After restore'};
    const titles = [split ? 'Split APFS' : 'Native APFS', 'Blood', 'Rust', 'Blood change', 'Rust change'];
    const key = metric.value;
    table(result, [key === 'times' ? 'Elapsed' : 'Cargo CPU', 'Calls per side', ...titles],
      Object.entries(phases).map(([id, label]) =>
        [label, control.counts[id], ...compare(sides.map(s => series[s][key][id]), ms)]));
    const note = (split ? 'Blood and Rust changes use Split APFS as the baseline. ' :
      'Changes compare medians with the native control for this experiment. ') + 'Each timed Cargo command ' +
      'includes child processes. Source edits, result checks and storage checkpoints sit outside that timer. ' +
      (key === 'compiler_cpu_ms' ? 'CPU sums user and system time across jobs. ' : '') +
      (n === 1 ? 'Repeated edits in one trial give limited evidence about variation between builds. ' : '');
    add(result, 'p', note, 'note');
    table(result, ['Host space', ...titles], Object.entries(stages).map(([id, label]) =>
      [label, ...compare(sides.map(s => series[s].storage[id].host), space)]));
    if (split) splitChecks(series, phases);
    const details = add(result, 'details');
    add(details, 'summary', split ? 'Both output directories and helper resources' : 'Helper resources');
    if (split) {
      table(details, ['After tests', 'Intermediates', 'Native target', 'Combined', 'Distinct copies'],
        sides.map(s => {
          const point = series[s].storage.tested;
          return [s === 'native' ? 'Split APFS' : s, space(point.cache), space(point.native), space(point.host),
            series[s].distinct + ' of ' + n];
        }));
      add(details, 'p', 'The native target includes the managed executable, generation metadata and any separate ' +
        'Cargo copy. The intermediate tree includes the symlink. The last column counts trials where Cargo’s ' +
        'public executable had a different inode. Each trial adds both directories before taking medians. ' +
        'Shared APFS extents can affect physical use.');
    }
    table(details, ['Engine', 'Helper CPU', 'Helper peak RSS'], sides.slice(1).map(s =>
      [s, ms(series[s].helper.cpu_ms), (series[s].helper.peak_rss_bytes / 1048576).toFixed(1) + ' MiB']));
    add(details, 'p', 'Helper CPU spans the initial checkpoint through the last checkpoint before readback ' +
      'and remount. Peak resident memory covers that helper through the same endpoint. Native APFS uses no ' +
      'helper. Compiler memory was not sampled.');
  }
  function visibility() { section.hidden = Boolean(task && task.value !== 'otto'); }
  if (task) task.addEventListener('change', visibility);
  visibility();
  update();
}
