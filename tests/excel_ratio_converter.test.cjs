// Runs without browser dependencies: exercises the production DOM handlers through a small DOM stub.
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const source = readFileSync(join(__dirname, '../app/static/excel-ratio-converter.js'), 'utf8');

function runCases(source, check) {
  function mock(lang = 'zh-CN') {
    const els = new Map();
    const make = () => ({
      value: '', textContent: '', className: '', disabled: false,
      children: [], events: {}, hidden: false,
      appendChild(node) { this.children.push(node); },
      append(...nodes) { this.children.push(...nodes); },
      replaceChildren(...nodes) { this.children = nodes; this.textContent = ''; },
      addEventListener(type, handler) { this.events[type] = handler; },
      setAttribute() {}, focus() {},
      querySelectorAll() { return []; },
      style: {}
    });
    const doc = { documentElement: { lang },
      getElementById(id) { if (!els.has(id)) els.set(id, make()); return els.get(id); },
      createElement: make
    };
    doc.getElementById('numberConvention').value = 'auto';
    const windowMock = { addEventListener() {}, requestAnimationFrame() {}, matchMedia: () => ({matches:false}) };
    const clipboard = { value: '', writeText(text) { this.value = text; return Promise.resolve(); } };
    const code = source + '\nreturn {run: () => convertData(), paste(value) { sourceInput.value = value; updateInputPreview(); }, ' +
      'setConvention(value) { document.getElementById("numberConvention").value = value; ' +
      'document.getElementById("numberConvention").events.change?.(); }, ' +
      'changeRatio: rebalanceRatios, reset: resetPage, copy: copyOutput, rows: () => outputRows };';
    const api = new Function('document','window','navigator',code)(doc,windowMock,{clipboard});
    const el = id => doc.getElementById(id);
    return { ...api, el, clipboard };
  }
  const result = (ui, expected, label) => {
    ui.run();
    check(JSON.stringify(ui.rows()) === JSON.stringify(expected), label + ': rows=' + JSON.stringify(ui.rows()));
    check(!ui.el('copyButton').disabled, label + ': copy enabled');
  };
  const blocked = (ui, label) => {
    ui.run();
    check(ui.rows().length === 0 && ui.el('copyButton').disabled, label + ': rows=' + JSON.stringify(ui.rows()));
    check(ui.el('validationStatus').textContent.length > 0, label + ': error visible');
  };
  // Existing documented example 750/400/150.
  let ui = mock();
  ui.paste('A/B\t1000\nA/C\t300');
  ui.changeRatio(0, 0, '0.6'); ui.changeRatio(1, 0, '0.5');
  result(ui, [['A','750'], ['B','400'], ['C','150']], 'existing weighted split');
  ui = mock();
  ui.paste('A/B\t1,50\nC/D\t1.234,56');
  result(ui, [['A','0.75'],['B','0.75'],['C','617.28'],['D','617.28']], 'decimal comma auto');
  ui = mock('en');
  ui.paste('A/B\t1,50'); result(ui,[['A','0.75'],['B','0.75']],'locale independent');
  ui = mock();
  ui.paste('A/B\t1,234.56'); result(ui,[['A','617.28'],['B','617.28']],'dot US');
  ui = mock();
  ui.paste('A/B\t1,234'); blocked(ui,'ambiguous default');
  ui.setConvention('dot'); result(ui,[['A','617'],['B','617']],'explicit dot');
  ui.setConvention('comma'); result(ui,[['A','0,617'],['B','0,617']],'explicit comma');
  ui.copy(); check(ui.clipboard.value === 'A\t0,617\nB\t0,617', 'comma TSV export');
  ui = mock();
  ui.setConvention('dot'); ui.paste('A/B\t1,50'); blocked(ui,'wrong explicit format');
  ui = mock(); ui.paste('A/B\t12,34,56'); blocked(ui,'malformed grouping');
  ui = mock(); ui.paste('A/B\t12.3.4'); blocked(ui,'malformed decimals');
  ui = mock(); ui.paste('A/B\t#VALUE!'); blocked(ui,'Excel error cell');
  ui = mock(); ui.paste('A/B\t12 345'); blocked(ui,'unsupported grouping');
  ui = mock(); ui.paste('A/B\t1e-100'); blocked(ui,'unsupported precision');
  ui = mock(); ui.paste('A/B\t100'); ui.changeRatio(0, 0, ''); blocked(ui,'invalid share');
  ui.changeRatio(0, 0, '0.6'); result(ui,[['A','60'],['B','40']],'corrected share');
  ui = mock(); ui.paste('A/B\t100\n\t100\nC/D\t100'); blocked(ui,'missing recipient');
  ui = mock(); ui.paste('A/B\t100\n   \t1'); blocked(ui,'whitespace recipient');
  ui = mock(); ui.paste('A/B\t100\n\t'); result(ui,[['A','50'],['B','50']],'blank row allowed');
  ui = mock();
  ui.paste('A/B/C\t1\t-1\tmemo\nA\t0.00000000001\t5\tnew');
  result(ui,[['A','0.33333333335','4.6666666666','memo'],['B','0.33333333333','-0.3333333333','memo'],['C','0.33333333333','-0.3333333333','memo']],'exact per-column summation and text preservation');
  // Sum visible output values, not unrounded intermediates.
  check(ui.el('reconciliationStatus').textContent.includes('1.00000000001'), 'reconciliation source total (B)');
  check(ui.el('reconciliationStatus').textContent.includes('4'), 'reconciliation source total (C)');
  ui = mock();
  ui.paste('A/B\t1e2\t2026-12-25\tProject X'); result(ui,[['A','50','2026-12-25','Project X'],['B','50','2026-12-25','Project X']],'scientific notation and text columns');
  ui.paste('A/B\t10'); ui.run(); ui.copy(); check(ui.clipboard.value === 'A\t5\nB\t5', 'dot TSV export'); ui.paste('A/B\t1,234'); blocked(ui,'stale output cleared');
  ui.reset(); check(ui.el('validationStatus').textContent === '' && ui.el('reconciliationStatus').textContent === '', 'reset clears warnings/totals');
  // Exact visible-value conservation across recurring and weighted positive/negative splits.
  let conservation = true;
  const toUnits = raw => { const [whole, fraction = ''] = raw.replace(/^-/, '').split('.'); return (raw.startsWith('-') ? -1n : 1n) * (BigInt(whole) * 10000000000n + BigInt(fraction.padEnd(10,'0'))); };
  for (let i = 1; i <= 100; i++) {
    const recipients = Array.from({length: (i % 7) + 2}, (_, n) => 'Name'+n).join('/');
    const amount = (i % 2 ? '-' : '') + String(i * 1234567) + '.123456789';
    ui = mock(); ui.setConvention('dot'); ui.paste(recipients + '\t' + amount); ui.changeRatio(0,0,'0.' + String(i).padStart(3,'0')); ui.run();
    const actual = ui.rows().reduce((total,row) => total + toUnits(row[1]), 0n);
    if (actual !== toUnits(amount)) conservation = false;
  }
  check(conservation, '100 weighted positive/negative splits conserve exported values');
}

let passed = 0;
const failures = [];
runCases(source, (ok, label) => { if (ok) passed++; else failures.push(label); });
console.log(passed + ' assertions passed');
if (failures.length) {
  console.error(failures.join('\n'));
  process.exitCode = 1;
}
