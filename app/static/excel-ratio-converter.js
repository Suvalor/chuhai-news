const zh = document.documentElement.lang === 'zh-CN';
const shape = (rows, cols) => zh ? `${rows} 行 · ${cols} 列` : `Rows: ${rows} · Columns: ${cols}`;
const sourceInput = document.getElementById('sourceInput');
const inputPreview = document.getElementById('inputPreview');
const formulaList = document.getElementById('formulaList');
const formulaMeta = document.getElementById('formulaMeta');
const outputPreview = document.getElementById('outputPreview');
const inputMeta = document.getElementById('inputMeta');
const inputListMeta = document.getElementById('inputListMeta');
const outputMeta = document.getElementById('outputMeta');
const copyButton = document.getElementById('copyButton');
const copyStatus = document.getElementById('copyStatus');
const numberConvention = document.getElementById('numberConvention');
const validationStatus = document.getElementById('validationStatus');
const reconciliationStatus = document.getElementById('reconciliationStatus');
let outputRows = [];
let formulaRows = [];

function parseClipboardTable(value) {
  const normalized = value.replace(/\r\n?/g, '\n').replace(/\n$/, '');
  if (!normalized) return [];

  const rows = normalized.split('\n').map((row) => row.split('\t'));
  const maxColumns = Math.max(...rows.map((row) => row.length));
  return rows.map((row) => [
    ...row,
    ...Array(Math.max(0, maxColumns - row.length)).fill('')
  ]);
}

// Exact base-10 representation. Scale is capped so an untrusted pasted exponent
// cannot cause a huge BigInt allocation. Excel has 15 significant digits.
const MAX_SCALE = 20;
const MIN_ALLOCATION_SCALE = 10;
const pow10 = (n) => 10n ** BigInt(n);

function readDecimal(value, convention) {
  const decimal = convention === 'comma' ? ',' : '.';
  const grouping = convention === 'comma' ? '.' : ',';
  const d = decimal === '.' ? '\\.' : ',';
  const g = grouping === '.' ? '\\.' : ',';
  // Grouping must have a nonzero leading group and exactly three digits
  // thereafter. The decimal separator is permitted once.
  const pattern = new RegExp(
    '^[+-]?(?:(?:\\d+|[1-9]\\d{0,2}(?:' + g + '\\d{3})+)(?:' + d + '\\d*)?|' +
    d + '\\d+)(?:[eE][+-]?\\d+)?$'
  );
  if (value.length > 100 || !pattern.test(value)) return null;
  const canonical = value.split(grouping).join('').replace(decimal, '.');
  const match = canonical.match(/^([+-]?)(\d*)(?:\.(\d*))?(?:[eE]([+-]?\d+))?$/);
  if (!match) return null;
  const [, sign, whole, fraction = '', exponent = '0'] = match;
  const exp = Number(exponent);
  if (!Number.isInteger(exp) || Math.abs(exp) > 30) return null;
  let digits = (whole + fraction).replace(/^0+(?=\d)/, '');
  let scale = fraction.length - exp;
  if (scale < 0) {
    digits += '0'.repeat(-scale);
    scale = 0;
  }
  while (scale > 0 && digits.endsWith('0')) {
    digits = digits.slice(0, -1);
    scale -= 1;
  }
  if (!digits || /^0+$/.test(digits)) return { coefficient: 0n, scale: 0 };
  if (scale > MAX_SCALE || digits.length - scale > 30) return null;
  const coefficient = BigInt(digits) * (sign === '-' ? -1n : 1n);
  return { coefficient, scale };
}

function readCell(raw, convention) {
  const value = raw.trim();
  if (!value) return { kind: 'text', value: raw };
  const dot = convention !== 'comma' && readDecimal(value, 'dot');
  const comma = convention !== 'dot' && readDecimal(value, 'comma');
  if (dot && comma && (dot.coefficient !== comma.coefficient || dot.scale !== comma.scale)) {
    return { kind: 'error', reason: 'ambiguous' };
  }
  if (dot || comma) return { kind: 'number', ...(dot || comma) };
  // Preserve ordinary text (including dates and notes) as before. A cell made
  // up of numeric syntax, or a currency/percent value, must not silently turn
  // into text or bypass the totals.
  if (/^[+\-]?(?=[\d.,\s]*\d)[\d.,\s]+(?:[eE][+\-]?\d*)?[%\-]?$/.test(value) ||
      /^#(?:N\/A|VALUE!|REF!|DIV\/0!|NUM!|NAME\?|NULL!|SPILL!|CALC!)$/i.test(value) ||
      /^(?:[+\-]?\p{Sc}\s*[\d.,\s]+|[+\-]?[\d.,\s]+\s*\p{Sc})$/u.test(value)) {
    return { kind: 'error', reason: 'invalid' };
  }
  return { kind: 'text', value: raw };
}

function columnName(index) {
  let result = '';
  for (let n = index + 1; n > 0; n = Math.floor((n - 1) / 26)) {
    result = String.fromCharCode(65 + (n - 1) % 26) + result;
  }
  return result;
}

function formatUnits(value, scale, convention) {
  const sign = value < 0n ? '-' : '';
  const digits = (value < 0n ? -value : value).toString().padStart(scale + 1, '0');
  if (!scale) return sign + digits;
  const fraction = digits.slice(-scale).replace(/0+$/, '');
  return sign + digits.slice(0, -scale) +
    (fraction ? (convention === 'comma' ? ',' : '.') + fraction : '');
}

function allocateUnits(value, weights) {
  // Largest remainder: the sum of the displayed/copied pieces must equal the
  // original cell, including recurring decimals and negative numbers.
  const sign = value < 0n ? -1n : 1n;
  const absolute = value * sign;
  const denominator = weights.reduce((total, weight) => total + weight, 0n);
  const pieces = weights.map((weight, index) => ({
    index, units: absolute * weight / denominator,
    remainder: absolute * weight % denominator
  }));
  let left = absolute - pieces.reduce((total, piece) => total + piece.units, 0n);
  const order = [...pieces].sort((a, b) =>
    a.remainder === b.remainder ? a.index - b.index : a.remainder > b.remainder ? -1 : 1
  );
  for (const piece of order) {
    if (!left) break;
    piece.units += 1n;
    left -= 1n;
  }
  return pieces.map((piece) => piece.units * sign);
}

function formatNumber(value) {
  if (Number.isInteger(value)) return String(value);
  return String(Number(value.toFixed(10)));
}

function splitNames(value) {
  return value
    .split('/')
    .map((name) => name.trim())
    .filter(Boolean);
}

function equalRatios(count) {
  if (!count) return [];
  const ratio = 1 / count;
  return Array.from({ length: count }, () => ratio);
}

function createFormulaRows(rows) {
  return rows.map((row) => {
    const names = splitNames(row[0] || '');
    return {
      source: row,
      names,
      ratios: equalRatios(names.length),
      weights: names.map(() => 1n),
      invalidRatio: false
    };
  });
}

function buildTable(rows) {
  if (!rows.length) return null;

  const shell = document.createElement('div');
  shell.className = 'table-shell';
  const table = document.createElement('table');
  table.className = 'paired-table input-data-table';
  const head = document.createElement('thead');
  const headRow = document.createElement('tr');

  rows[0].forEach((_, index) => {
    const cell = document.createElement('th');
    cell.scope = 'col';
    cell.textContent = columnName(index);
    headRow.appendChild(cell);
  });

  head.appendChild(headRow);
  table.appendChild(head);

  const body = document.createElement('tbody');
  rows.forEach((row) => {
    const tableRow = document.createElement('tr');
    row.forEach((value) => {
      const cell = document.createElement('td');
      cell.textContent = value;
      tableRow.appendChild(cell);
    });
    body.appendChild(tableRow);
  });

  table.appendChild(body);
  shell.appendChild(table);
  return shell;
}

function renderPreview(container, rows, emptyText) {
  container.className = '';
  container.replaceChildren();
  const table = buildTable(rows);

  if (table) {
    container.appendChild(table);
  } else {
    container.className = 'empty-state';
    container.textContent = emptyText;
  }
}

function updateInputPreview() {
  const rows = parseClipboardTable(sourceInput.value);
  const columns = rows[0]?.length || 0;
  inputMeta.textContent = shape(rows.length, columns);
  inputListMeta.textContent = shape(rows.length, columns);
  renderPreview(inputPreview, rows, (zh ? '粘贴 Excel 数据后，此处显示行列预览。' : 'Paste Excel data to preview its rows and columns.'));
  formulaRows = createFormulaRows(rows);
  renderFormulaRows();
  clearOutput();
}

function renderFormulaRows() {
  formulaList.replaceChildren();
  const validRows = formulaRows.filter((row) => row.names.length);
  formulaMeta.textContent = zh ? `${validRows.length} 行待分配` : `Rows to allocate: ${validRows.length}`;

  if (!validRows.length) {
    formulaList.className = 'empty-state';
    formulaList.textContent = (zh ? '粘贴数据后，此处生成逐行分配公式。' : 'Paste data to see the allocation for each row.');
    return;
  }

  formulaList.className = 'formula-list';
  const table = document.createElement('table');
  table.className = 'paired-table formula-data-table';
  const head = document.createElement('thead');
  const headRow = document.createElement('tr');
  const maxColumns = Math.max(...validRows.map((row) => row.source.length));

  Array.from({ length: maxColumns }, (_, index) => {
    const cell = document.createElement('th');
    cell.scope = 'col';
    cell.textContent = columnName(index);
    headRow.appendChild(cell);
  });

  head.appendChild(headRow);
  table.appendChild(head);
  const body = document.createElement('tbody');

  formulaRows.forEach((formulaRow, rowIndex) => {
    const row = document.createElement('tr');
    const formulaCell = document.createElement('td');
    const formulaContent = document.createElement('div');
    formulaContent.className = 'formula-cell';
    const total = document.createElement('span');
    total.className = 'formula-total';
    total.textContent = (zh ? '合计 = 1' : 'Total = 1');

    const members = document.createElement('div');
    members.className = 'formula-members';
    if (!formulaRow.names.length) {
      const emptyName = document.createElement('span');
      emptyName.className = 'member-name';
      emptyName.textContent = (zh ? '未识别' : 'No name');
      members.appendChild(emptyName);
    }
    formulaRow.names.forEach((name, memberIndex) => {
      const member = document.createElement('label');
      member.className = 'member-ratio';

      const nameText = document.createElement('span');
      nameText.className = 'member-name';
      nameText.textContent = name;

      const input = document.createElement('input');
      input.className = 'ratio-input';
      input.type = 'number';
      input.min = '0';
      input.max = '1';
      input.step = 'any';
      input.readOnly = formulaRow.names.length === 1;
      input.value = formatNumber(formulaRow.ratios[memberIndex]);
      input.setAttribute('aria-label', zh ? `第 ${rowIndex + 1} 行 ${name} 的比例` : `Ratio for ${name}, row ${rowIndex + 1}`);
      input.addEventListener('input', () => {
        rebalanceRatios(rowIndex, memberIndex, input.value);
      });

      member.append(nameText, input);
      members.appendChild(member);
    });

    formulaContent.append(members, total);
    formulaCell.appendChild(formulaContent);
    row.appendChild(formulaCell);

    formulaRow.source.slice(1).forEach((value) => {
      const cell = document.createElement('td');
      cell.textContent = value;
      row.appendChild(cell);
    });

    for (let index = formulaRow.source.length; index < maxColumns; index += 1) {
      row.appendChild(document.createElement('td'));
    }

    body.appendChild(row);
  });

  table.appendChild(body);
  formulaList.appendChild(table);
  scheduleRowHeightSync();
}

function syncPairedRowHeights() {
  const inputRows = inputPreview.querySelectorAll('tbody tr');
  const formulaTableRows = formulaList.querySelectorAll('tbody tr');
  const rowCount = Math.min(inputRows.length, formulaTableRows.length);

  inputRows.forEach((row) => {
    row.style.height = '';
  });
  formulaTableRows.forEach((row) => {
    row.style.height = '';
  });

  if (window.matchMedia('(max-width: 980px)').matches) return;

  for (let index = 0; index < rowCount; index += 1) {
    const height = Math.max(
      inputRows[index].getBoundingClientRect().height,
      formulaTableRows[index].getBoundingClientRect().height
    );
    inputRows[index].style.height = `${height}px`;
    formulaTableRows[index].style.height = `${height}px`;
  }
}

function scheduleRowHeightSync() {
  window.requestAnimationFrame(syncPairedRowHeights);
}

function rebalanceRatios(rowIndex, changedIndex, rawValue) {
  const row = formulaRows[rowIndex];
  if (!row || row.ratios.length < 2) return;

  const exact = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/.test(rawValue)
    ? readDecimal(rawValue, 'dot') : null;
  const denominator = exact && pow10(exact.scale);
  if (!exact || exact.coefficient < 0n || exact.coefficient > denominator) {
    row.invalidRatio = true;
    clearOutput();
    return;
  }
  row.invalidRatio = false;
  const changedValue = Number(rawValue);
  const remainingCount = row.ratios.length - 1;
  row.weights = row.ratios.map((_, index) => index === changedIndex
    ? exact.coefficient * BigInt(remainingCount) : denominator - exact.coefficient);
  const remainingValue = remainingCount ? (1 - changedValue) / remainingCount : 0;
  row.ratios = row.ratios.map((_, index) => (
    index === changedIndex ? changedValue : remainingValue
  ));

  const tableRow = formulaList.querySelectorAll('tbody tr')[rowIndex];
  const inputs = tableRow?.querySelectorAll('.ratio-input') || [];
  inputs.forEach((input, index) => {
    if (index !== changedIndex) {
      input.value = formatNumber(row.ratios[index]);
    }
  });

  clearOutput();
}

function clearOutput() {
  outputRows = [];
  validationStatus.textContent = '';
  reconciliationStatus.textContent = '';
  copyStatus.textContent = '';
  outputMeta.textContent = (zh ? '等待转换' : 'Awaiting conversion');
  document.getElementById('rowCount').textContent = '0';
  document.getElementById('columnCount').textContent = '0';
  document.getElementById('numberCount').textContent = '0';
  copyButton.disabled = true;
  renderPreview(outputPreview, [], (zh ? '完成转换后，此处显示输出结果。' : 'The converted results will appear here.'));
}

function convertData() {
  clearOutput();
  if (!formulaRows.length) {
    sourceInput.focus();
    return;
  }

  const convention = numberConvention.value;
  const maxColumns = formulaRows[0].source.length;
  const columns = Array(Math.max(0, maxColumns - 1)).fill(MIN_ALLOCATION_SCALE);
  const numericColumns = columns.map(() => false);
  const errors = [];
  const parsedRows = formulaRows.map((row, rowIndex) => {
    const rowNumber = rowIndex + 1;
    if (!row.names.length && row.source.some((cell) => cell.trim())) {
      errors.push(zh ? '第 ' + rowNumber + ' 行（A 列）：缺少姓名。' :
        'Row ' + rowNumber + ' (column A): missing name.');
    }
    if (row.invalidRatio) {
      errors.push(zh ? '第 ' + rowNumber + ' 行：比例须为 0 到 1 之间的数字。' :
        'Row ' + rowNumber + ': enter a share between 0 and 1.');
    }
    const cells = row.source.slice(1).map((raw, index) => {
      const cell = readCell(raw, convention);
      if (cell.kind === 'error') {
        const location = zh ? '第 ' + rowNumber + ' 行（' + columnName(index + 1) + ' 列）：' :
          'Row ' + rowNumber + ' (column ' + columnName(index + 1) + '): ';
        const message = cell.reason === 'ambiguous'
          ? (zh ? '数字格式有歧义，请选择实际数字格式。' : 'Ambiguous number; select its actual number format.')
          : (zh ? '数字格式或精度不合法，请检查分隔符及原始值。' : 'Invalid number format or precision; check separators and value.');
        errors.push(location + message);
      } else if (cell.kind === 'number') {
        columns[index] = Math.max(columns[index], cell.scale);
        numericColumns[index] = true;
      }
      return cell;
    });
    return { row, cells };
  });

  if (errors.length) {
    outputMeta.textContent = zh ? '未分配：请更正输入' : 'Not allocated: correct the input';
    validationStatus.textContent = errors.slice(0, 20).join('\n') +
      (errors.length > 20 ? '\n' + (zh ? '还有 ' + (errors.length - 20) + ' 项错误。' :
        'And ' + (errors.length - 20) + ' more errors.') : '');
    return;
  }

  const summary = new Map();
  const sourceTotals = columns.map(() => 0n);
  parsedRows.forEach(({ row, cells }) => {
    if (!row.names.length) return; // entirely blank row
    row.names.forEach((name) => {
      if (!summary.has(name)) summary.set(name, columns.map(() => ''));
    });
    cells.forEach((cell, index) => {
      if (cell.kind === 'number') {
        const units = cell.coefficient * pow10(columns[index] - cell.scale);
        sourceTotals[index] += units;
        const pieces = allocateUnits(units, row.weights);
        row.names.forEach((name, memberIndex) => {
          const current = summary.get(name);
          current[index] = (typeof current[index] === 'bigint' ? current[index] : 0n) + pieces[memberIndex];
        });
      } else {
        row.names.forEach((name) => {
          const current = summary.get(name);
          if (current[index] === '') current[index] = cell.value;
        });
      }
    });
  });

  const allocatedTotals = columns.map(() => 0n);
  let convertedNumbers = 0;
  outputRows = Array.from(summary, ([name, values]) => [
    name,
    ...values.map((value, index) => {
      if (typeof value !== 'bigint') return value;
      allocatedTotals[index] += value;
      convertedNumbers += 1;
      return formatUnits(value, columns[index], convention);
    })
  ]);

  // Check the exact amounts represented by the visible and exported cells.
  if (sourceTotals.some((total, index) => total !== allocatedTotals[index])) {
    clearOutput();
    outputMeta.textContent = zh ? '分配中止' : 'Allocation stopped';
    validationStatus.textContent = zh ? '分配总额不一致，未生成结果。' : 'Totals do not reconcile; no result generated.';
    return;
  }
  reconciliationStatus.textContent = columns.flatMap((scale, index) => {
    if (!numericColumns[index]) return [];
    const source = formatUnits(sourceTotals[index], scale, convention);
    const allocated = formatUnits(allocatedTotals[index], scale, convention);
    return [zh ? columnName(index + 1) + ' 列：源合计 ' + source + ' = 分配合计 ' + allocated :
      'Column ' + columnName(index + 1) + ': source ' + source + ' = allocated ' + allocated];
  }).join('\n');

  renderPreview(outputPreview, outputRows, (zh ? '完成转换后，此处显示输出结果。' : 'The converted results will appear here.'));
  document.getElementById('rowCount').textContent = outputRows.length;
  document.getElementById('columnCount').textContent = maxColumns;
  document.getElementById('numberCount').textContent = convertedNumbers;
  outputMeta.textContent = shape(outputRows.length, maxColumns);
  copyStatus.textContent = '';
  copyButton.disabled = outputRows.length === 0;
}

async function copyOutput() {
  if (!outputRows.length) return;
  const text = outputRows.map((row) => row.join('\t')).join('\n');
  try {
    await navigator.clipboard.writeText(text);
    copyStatus.textContent = zh ? '已复制' : 'Copied';
  } catch {
    copyStatus.textContent = zh ? '复制失败，请选中结果复制' : 'Copy failed. Select the results to copy.';
  }
}

function resetPage() {
  sourceInput.value = '';
  formulaRows = [];
  inputMeta.textContent = shape(0, 0);
  inputListMeta.textContent = shape(0, 0);
  formulaMeta.textContent = zh ? '0 行待分配' : 'Rows to allocate: 0';
  renderPreview(inputPreview, [], (zh ? '粘贴 Excel 数据后，此处显示行列预览。' : 'Paste Excel data to preview its rows and columns.'));
  formulaList.className = 'empty-state';
  formulaList.textContent = (zh ? '粘贴数据后，此处生成逐行分配公式。' : 'Paste data to see the allocation for each row.');
  clearOutput();
  sourceInput.focus();
}

sourceInput.addEventListener('input', updateInputPreview);
numberConvention.addEventListener('change', clearOutput);
window.addEventListener('resize', scheduleRowHeightSync);
document.getElementById('convertButton').addEventListener('click', convertData);
document.getElementById('resetButton').addEventListener('click', resetPage);
copyButton.addEventListener('click', copyOutput);
