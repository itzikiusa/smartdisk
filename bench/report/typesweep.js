'use strict';

function renderTypeSweep(data) {
  const types = data.types;
  const density = document.getElementById('density');
  document.getElementById('type-sweep')?.remove();
  function add(parent, tag, text, style) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (style) element.className = style;
    parent.append(element);
    return element;
  }
  const details = document.createElement('details');
  details.id = 'type-sweep';
  add(details, 'summary', 'Compression by file type');
  add(details, 'p', 'Each group uses up to ' + types.sample_mib + ' MiB of its own data. The sample spans files in byte order. ' +
    'Every decoded block matched the original. Payload ratio divides sample bytes by payload bytes after raw fallback, zero holes and checksums. ' +
    'It excludes block sharing, allocation rounding and storage metadata. Measure a mounted volume to determine actual disk savings. ' +
    'Speeds measure codec calls alone.');
  if (types.groups.some(group => ['go_module_zip', 'cargo_registry_crate'].includes(group.id))) {
    add(details, 'p', 'Dependency archives were sampled as downloaded. Unpacked source rows cover only the listed extensions. ' +
      'These groups can contain different packages and sizes.');
  }
  const controls = add(details, 'div', undefined, 'controls');
  function menu(id, title, items) {
    const select = add(add(controls, 'label', title), 'select');
    select.id = id;
    for (const [key, label] of Object.entries(items)) add(select, 'option', label).value = key;
    select.addEventListener('change', draw);
    return select;
  }
  const metrics = {ratio:'Payload ratio', encode:'Encode speed · MiB/s', decode:'Decode speed · MiB/s'};
  const size = menu('type-block', 'Block size', {64:'64 KiB', 128:'128 KiB'});
  const metric = menu('type-metric', 'Measure', metrics);
  const results = add(details, 'div');
  results.setAttribute('aria-live', 'polite');
  const number = (n, digits) => n.toLocaleString('en-US',
    {minimumFractionDigits:digits, maximumFractionDigits:digits});
  function draw() {
    const headings = ['File type','Files','Input MiB','Sample MiB', ...types.codecs];
    const table = document.createElement('table');
    table.setAttribute('aria-label', metrics[metric.value] + ' by file type at ' + size.value + ' KiB');
    const head = add(add(table, 'thead'), 'tr');
    for (const text of headings) add(head, 'th', text).scope = 'col';
    const body = add(table, 'tbody');
    for (const group of types.groups) {
      const line = add(body, 'tr');
      add(line, 'th', group.label).scope = 'row';
      const cells = [number(group.files, 0), number(group.logical_bytes / 1048576, 2),
        number(group.sample_bytes / 1048576, 2)];
      for (const item of group.rows[size.value]) {
        const value = item[metric.value];
        cells.push(value == null ? 'All zeros' : metric.value === 'ratio' ? number(value, 2) + '×' : number(value, 1));
      }
      cells.forEach((value, i) => { add(line, 'td', value).dataset.label = headings[i + 1]; });
    }
    results.replaceChildren(table);
  }
  draw();
  if (types.codecs.length === 3) add(details, 'p', 'LZMESH and LZRAVEN require macOS 27 or newer.');
  const codecDetails = density.querySelector('details');
  if (codecDetails) codecDetails.after(details);
  else density.append(details);
}
