'use strict';

// Mirror mix.py. Convert SI GB to integer bytes before checking limits so
// e.g. 0.1 GB + 0.2 GB fills a 0.3 GB drive exactly.
function mixCheckouts(data) {
  return data.performance?.trees?.groups?.find(g => ['native', 'rust', 'blood'].every(k => g.sides[k]));
}

function mixPlan(data, drive = 1000, rust = 180, go = 40, stage = 'tested', goal = 2,
                 goBasis = data.go_tools?.cases?.native ? 'tools' : 'fixture') {
  const gb = 1e9;
  function bytes(n) {
    const size = Math.round(n * gb);
    if (n < 0 || !Number.isSafeInteger(size) || size / gb !== n) {
      throw new RangeError('Enter nonnegative GB amounts, accurate to whole bytes, below 9,007,200 GB.');
    }
    return size;
  }
  function project(size, host, native) {
    if (!size) return 0;
    if (![host, native].every(n => Number.isFinite(n) && n > 0)) {
      throw new Error('The report lacks a matching storage measurement for this mix.');
    }
    return size * (host / native);
  }
  drive = bytes(drive);
  rust = bytes(rust);
  go = bytes(go);
  const goOptions = new Map([['tools', data.go_tools?.cases]]);
  data.go_tools?.alternatives?.forEach((p, i) => goOptions.set('alternative-' + i, p.cases));
  if (!drive) throw new RangeError('Drive size must be greater than zero.');
  if (rust + go > drive) throw new RangeError('Rust outputs and Go cache together exceed the drive size.');
  const placements = data.cache_options?.placements ?? {};
  const placement = Object.hasOwn(placements, stage) ? placements[stage] : null;
  if ((!placement && !['built', 'edited', 'tested', 'trees'].includes(stage)) || ![2, 4, 10, 100].includes(goal)
      || (goBasis !== 'fixture' && !goOptions.has(goBasis))) {
    throw new RangeError('Choose a listed Rust workload, Go sample and capacity goal.');
  }
  const native = drive - rust - go;
  const limit = drive / goal;
  const budget = limit - native;
  const summary = {
    native:native / gb, fraction:native / drive, cap:native ? drive / native : null,
    limit:limit / gb, required:budget > 0 ? (rust + go) / budget : null
  };
  const otto = data.workloads?.otto;
  const cache = data.workloads?.go;
  const tools = goOptions.get(goBasis);
  const trees = mixCheckouts(data)?.sides;
  const base = otto?.native?.stages?.[stage];
  function record(engine, cargo, shared) {
    const used = native + cargo + shared;
    if (!Number.isFinite(used) || used <= 0) throw new Error('Invalid projected host allocation.');
    summary[engine] = {
      cargo:cargo / gb, go:shared / gb, used:used / gb, saved:(drive - used) / gb,
      ratio:drive / used, meets:used <= limit
    };
  }
  for (const engine of ['blood', 'rust']) {
    const pair = placement?.sides?.[engine];
    const cargo = placement ? project(rust, pair?.host, pair?.base) : stage === 'trees'
      ? project(rust, trees?.[engine]?.host_bytes, trees?.native?.host_bytes)
      : project(rust, otto?.[engine]?.stages?.[stage]?.physical_bytes,
        base?.apfs_unique_bytes ?? base?.stat_allocated_bytes);
    const shared = goOptions.has(goBasis)
      ? project(go, tools?.[engine]?.host, tools?.native?.host)
      : project(go, cache?.[engine]?.physical_bytes, cache?.native?.allocated_bytes);
    record(engine, cargo, shared);
  }
  const apfs = data.cache_options?.apfs;
  if (apfs) record('apfs', project(rust, apfs.cargo.host, apfs.cargo.base), project(go, apfs.go.host, apfs.go.base));
  return summary;
}

function renderMix(data) {
  const root = document.getElementById('mix-planner');
  root.replaceChildren();
  root.setAttribute('aria-labelledby', 'mix-title');
  const num = (n, digits = 2) => n.toLocaleString('en-US', {maximumFractionDigits:digits});
  const ratio = n => (n < 0.001 ? '<0.001' : num(n, 3)) + '×';
  const space = n => {
    if (n === 0 || Math.abs(n) >= 1) return num(n) + ' GB';
    if (Math.abs(n) >= 1e-3) return num(n * 1e3) + ' MB';
    if (Math.abs(n) >= 1e-6) return num(n * 1e6) + ' kB';
    return num(n * 1e9) + ' B';
  };
  function add(parent, tag, text, style) {
    const child = document.createElement(tag);
    if (text !== undefined) child.textContent = text;
    if (style) child.className = style;
    parent.append(child);
    return child;
  }
  function amount(label, id, initial) {
    const field = add(add(controls, 'label', label), 'input');
    field.id = 'mix-' + id;
    field.type = 'number';
    field.required = true;
    field.min = '0';
    field.step = 'any';
    field.inputMode = 'decimal';
    field.value = initial;
    field.setAttribute('aria-describedby', 'mix-hint mix-error');
    field.addEventListener('input', update);
    return field;
  }
  function menu(label, id, entries) {
    const field = add(add(controls, 'label', label), 'select');
    field.id = 'mix-' + id;
    for (const [value, title] of entries) add(field, 'option', title).value = value;
    field.addEventListener('change', update);
    return field;
  }

  const heading = add(root, 'div', undefined, 'heading');
  add(heading, 'h2', 'How much of your drive could you save?').id = 'mix-title';
  add(heading, 'span', 'Estimate · decimal GB');
  add(root, 'p', 'Start with a full drive. Enter the space these folders use on native APFS. ' +
    'Try 70, 150 or 180 GB of Rust builds, or enter your own amount. The estimate scales the full Otto ' +
    'build and a smaller Go cache sample. Everything else stays unchanged.').id = 'mix-hint';
  const controls = add(root, 'div', undefined, 'controls');
  const drive = amount('Drive size (GB)', 'drive', 1000);
  const rust = amount('Rust builds (GB)', 'rust', 180);
  const go = amount('Go cache (GB)', 'go', 40);
  const sizes = add(root, 'datalist');
  sizes.id = 'mix-sizes';
  for (const n of [70, 150, 180]) add(sizes, 'option').value = n;
  rust.setAttribute('list', sizes.id);
  const group = mixCheckouts(data);
  const placements = data.cache_options?.placements ?? {};
  const stage = menu('Rust workload on volume', 'stage', [
    ...(group ? [['trees', group.trees + ' independent checkouts']] : []),
    ...Object.entries(placements).map(([k, row]) => [k, row.label]),
    ['tested', 'After edits and tests'], ['built', 'First build'], ['edited', 'After edits and restore']
  ]);
  const goBasis = data.go_tools?.cases?.native ? menu('Go sample on volume', 'go-sample', [
    ['tools', 'Tools · ' + data.go_tools.label],
    ...(data.go_tools.alternatives || []).map((p, i) => ['alternative-' + i, 'Tools · ' + p.label]),
    ['fixture', 'Two checkouts']
  ]) : null;
  const goal = menu('Whole-drive goal', 'goal', [2, 4, 10, 100].map(n => [n, n + '×']));
  const error = add(root, 'p', undefined, 'cost');
  error.id = 'mix-error';
  error.setAttribute('role', 'alert');
  const status = add(root, 'div');
  status.setAttribute('role', 'status');
  status.setAttribute('aria-atomic', 'true');
  const summary = add(status, 'p');
  summary.id = 'mix-summary';
  const goalNote = add(status, 'p', undefined, 'note');
  goalNote.id = 'mix-goal-status';
  const target = add(root, 'div');
  if (data.cache_options?.apfs) {
    add(root, 'p', 'APFS once uses the one-time cache tools. Only the Rust and Blood rows change with the workload ' +
      'menus. The APFS estimate excludes previous copies. New writes can use ordinary space.', 'note');
  }
  const details = add(root, 'details');
  add(details, 'summary', 'How the planner estimates space');
  add(details, 'p', 'Each workload uses its measured host storage divided by the matching native allocation. ' +
    'The mounted rows include the entire backing store. Single builds assume no sharing between checkouts. ' +
    'The Go sample uses a fresh build cache.');
  if (data.cache_options?.apfs) {
    add(details, 'p', 'The APFS row pools space across all Rust trials after source restoration and ' +
      'uses the median Go tools cache after readback. It leaves out temporary space during setup.');
  }
  const scenario = add(status, 'p', undefined, 'note');
  add(details, 'p', 'The whole-drive ratio divides the original allocation by total projected use. It represents ' +
    'effective capacity only if the proportions, file contents, sharing and overhead remain comparable. ' +
    'Negative savings indicate the files would exceed the drive size. APFS clones, snapshots and free-space ' +
    'reserves can change actual savings. Goal checks use unrounded values.');

  function update() {
    target.replaceChildren();
    summary.replaceChildren();
    goalNote.textContent = '';
    scenario.textContent = '';
    error.textContent = '';
    for (const field of [drive, rust, go]) field.removeAttribute('aria-invalid');
    const invalid = [drive, rust, go].filter(field => !field.validity.valid ||
      !Number.isFinite(field.valueAsNumber) || (field === drive && !drive.valueAsNumber));
    if (invalid.length) {
      for (const field of invalid) field.setAttribute('aria-invalid', 'true');
      error.textContent = 'Enter a positive drive size and zero or more GB in each cache field.';
      return;
    }
    const multiple = Number(goal.value);
    let result;
    try {
      result = mixPlan(data, drive.valueAsNumber, rust.valueAsNumber, go.valueAsNumber, stage.value, multiple, goBasis?.value);
    } catch (e) {
      if (e instanceof RangeError) {
        for (const field of [drive, rust, go]) field.setAttribute('aria-invalid', 'true');
      }
      error.textContent = e.message;
      return;
    }
    const engines = [['blood', 'Blood'], ['rust', 'Rust']];
    if (result.apfs) engines.push(['apfs', 'APFS once']);
    if (stage.value === 'trees') {
      scenario.textContent = 'Measured across ' + group.trees + ' builds of one revision with distinct tags. ' +
        'These builds used ' + space(group.sides.native.host_bytes / 1e9) + ' on ordinary APFS. ' +
        'The estimate keeps their measured block sharing. Different revisions can share less.';
    } else if (Object.hasOwn(placements, stage.value)) {
      scenario.textContent = 'Each volume row includes the native files and compressed dependencies ' +
        'after edits and restoration, scaled from its own control build.';
    }
    const message = engines.map(([key, name]) => {
      const row = result[key];
      return name + (row.saved >= 0 ? ' saves ' : ' needs ') + space(Math.abs(row.saved)) +
        (row.saved < 0 ? ' extra' : '') + ' (' + ratio(row.ratio) + ')';
    }).join('. ');
    add(summary, 'strong', message + '. ');
    summary.append(space(result.native) + ' (' + num(result.fraction * 100) + '%) stays unchanged. ');
    if (result.fraction === 1) {
      summary.append('With no caches selected, the drive stays at 1×.');
    } else if (result.cap === null) {
      summary.append('No unchanged files limit the ratio in this mix.');
    } else {
      summary.append('Even if the caches took almost no space, the drive ratio could only approach ' +
        ratio(result.cap) + '.');
    }
    const grid = add(target, 'table');
    grid.setAttribute('aria-label', 'Estimated space on the host and capacity goals');
    const titles = ['Method', 'Rust builds', 'Go cache', 'Total used', 'Saved', 'Drive ratio', 'Meets ' + multiple + '×?'];
    const head = grid.createTHead().insertRow();
    for (const text of titles) add(head, 'th', text).scope = 'col';
    const body = grid.createTBody();
    for (const [key, name] of engines) {
      const row = body.insertRow();
      add(row, 'th', name, key).scope = 'row';
      const value = result[key];
      const cells = [space(value.cargo), space(value.go), space(value.used), space(value.saved),
        ratio(value.ratio), value.meets ? 'Yes' : 'No'];
      cells.forEach((text, i) => { add(row, 'td', text).dataset.label = titles[i + 1]; });
    }
    const budget = space(result.limit);
    goalNote.textContent = result.required === null ?
      'A ' + multiple + '× goal is impossible for this mix. Unchanged files alone use at least the entire ' +
        budget + ' budget. Less than ' + num(100 / multiple) + '% of the drive could stay unchanged.' :
      'To reach ' + multiple + '×, today’s files must fit in ' + budget + '. That leaves ' +
        space(result.limit - result.native) + ' for the caches, requiring a combined ratio of at least ' +
        ratio(result.required) + '.';
  }
  update();
}
