/**
 * Read the currently rendered official ranking table in a browser page.
 * Pass this function to page.evaluate with { lottery_type, window }.
 * It has no imports or closure dependencies so the function is serializable.
 */
export function captureOfficialRankingDom(request) {
  const result = {
    status: 'INDETERMINATE',
    lottery_type: null,
    window: null,
    requested_scope: {
      lottery_type: request && typeof request.lottery_type === 'string' ? request.lottery_type : null,
      window: request && typeof request.window === 'string' ? request.window : null,
    },
    filters: {
      selected_lottery: null,
      selected_window: null,
      ticket_count_filter: null,
      all_ticket_counts: false,
      original_visibility: 'NOT_APPLICABLE',
    },
    items: [],
    issues: [],
    truncation: {
      dom_rows: 0,
      visible_rows: 0,
      captured_rows: 0,
      hidden_rows: 0,
      pagination_controls: 0,
      server_side_completeness: 'UNKNOWN',
      viewport_scrolled: false,
    },
    limitations: [
      '只包含目前 DOM 中已載入且可見的列，不會捲動或觸發載入。',
      '無法由 DOM 證明伺服器端是否省略了未載入列。',
      '頁面顯示的 UNKNOWN 只能證明可見文字，不能還原其來源是 null 或缺欄。',
      '不讀 API、Vue 私有狀態、開獎號碼或票面，也不包含 HTML。',
    ],
  }

  const issue = (code, details = {}) => result.issues.push({ code, ...details })
  const normalize = value => String(value ?? '').replace(/[\s\u00a0\u3000]+/g, ' ').trim()
  const normalizeHeader = value => normalize(value)
    .normalize('NFKC')
    .replace(/[\s\u00a0\u3000/／:_-]+/g, '')
    .toLowerCase()
  const root = document.querySelector('[data-testid="official-ranking-panel"]')
  if (!root) {
    issue('PANEL_MISSING')
    return result
  }

  const visible = element => {
    if (!element || typeof element.getClientRects !== 'function') return false
    let current = element
    while (current && current.nodeType === 1) {
      if (current.hasAttribute('hidden') || current.getAttribute('aria-hidden') === 'true') return false
      const view = current.ownerDocument && current.ownerDocument.defaultView
      if (view && typeof view.getComputedStyle === 'function') {
        const style = view.getComputedStyle(current)
        if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') return false
      }
      current = current.parentElement
    }
    const rectangles = element.getClientRects()
    return Boolean(rectangles && rectangles.length > 0)
  }

  const lotterySelect = root.querySelector('[data-testid="official-lottery"]')
  const windowSelect = root.querySelector('[data-testid="official-window"]')
  const ticketLabel = Array.from(root.querySelectorAll('label')).find(label => {
    const select = label.querySelector('select')
    const labelText = Array.from(label.childNodes)
      .filter(node => node.nodeType === 3)
      .map(node => node.textContent || '')
      .join(' ')
    return Boolean(select) && normalize(labelText).includes('注數')
  })
  const ticketSelect = ticketLabel && ticketLabel.querySelector('select')
  const originalToggle = root.querySelector('[data-testid="show-replaced-originals"]')

  if (!lotterySelect || !windowSelect || !ticketSelect) issue('FILTER_CONTROL_MISSING')
  for (const [name, control] of Object.entries({ lotterySelect, windowSelect, ticketSelect })) {
    if (control && !visible(control)) issue('FILTER_CONTROL_HIDDEN', { control: name })
  }
  if (lotterySelect) {
    result.lottery_type = normalize(lotterySelect.value) || null
    result.filters.selected_lottery = result.lottery_type
  }
  if (windowSelect) {
    result.window = normalize(windowSelect.value) || null
    result.filters.selected_window = result.window
  }
  if (ticketSelect) {
    result.filters.ticket_count_filter = normalize(ticketSelect.value) || null
    result.filters.all_ticket_counts = ticketSelect.value === 'ALL'
  }
  if (originalToggle) {
    result.filters.original_visibility = originalToggle.checked ? 'SHOWN' : 'HIDDEN'
    if (!visible(originalToggle)) issue('ORIGINAL_VISIBILITY_CONTROL_HIDDEN')
  }

  const lotteryValues = ['BIG_LOTTO', 'DAILY_539', 'POWER_LOTTO']
  const windowValues = ['FULL', 'RECENT_750', 'RECENT_300', 'RECENT_50']
  if (!lotteryValues.includes(result.lottery_type)) issue('LOTTERY_SCOPE_INVALID')
  if (!windowValues.includes(result.window)) issue('WINDOW_SCOPE_INVALID')
  if (!result.requested_scope.lottery_type || !result.requested_scope.window) {
    issue('REQUEST_SCOPE_REQUIRED')
  } else if (result.requested_scope.lottery_type !== result.lottery_type
    || result.requested_scope.window !== result.window) {
    issue('REQUEST_SCOPE_MISMATCH', {
      selected_lottery: result.lottery_type,
      selected_window: result.window,
    })
  }
  if (ticketSelect && ticketSelect.value !== 'ALL') issue('TICKET_FILTER_ACTIVE')
  if (originalToggle && !originalToggle.checked) issue('STRUCTURAL_ORIGINALS_HIDDEN')

  const alert = root.querySelector('[role="alert"]')
  if (alert && visible(alert)) issue('PAGE_ERROR_VISIBLE')
  const loadingText = Array.from(root.querySelectorAll('p')).some(element =>
    visible(element) && normalize(element.textContent).includes('載入中'))
  if (loadingText) issue('PAGE_LOADING')

  const tables = Array.from(root.querySelectorAll('table')).filter(visible)
  if (tables.length !== 1) {
    issue(tables.length === 0 ? 'VISIBLE_TABLE_MISSING' : 'MULTIPLE_VISIBLE_TABLES', { count: tables.length })
    result.truncation.pagination_controls = root.querySelectorAll('[aria-label*="下一頁"], [aria-label*="Next page"]').length
    return result
  }

  const table = tables[0]
  const headerRow = table.querySelector('thead tr')
  if (!headerRow) {
    issue('TABLE_HEADER_MISSING')
    return result
  }
  const fieldAliases = {
    rank: ['排名', 'rank'],
    strategy: ['策略', 'strategy'],
    ticket_count: ['注數', 'ticketcount'],
    strategy_version: ['策略版本', 'strategyversion'],
    execution_version: ['執行版本', 'executionversion'],
    dataset_identity: ['資料身份', 'datasetidentity'],
    run: ['run期別', 'run期'],
    successes: ['成功', 'success', 'successes'],
    evaluated: ['可評估', 'evaluated'],
    missing: ['缺漏', 'missing'],
    rate: ['成功率', 'rate'],
    baseline: ['基準', 'baseline'],
    delta: ['差值', 'delta'],
    structural_gain: ['結構增益', 'structuralgain', 'structuregain'],
    predictive_gain: ['預測增益', 'predictivegain'],
  }
  const aliasMap = Object.create(null)
  for (const [field, aliases] of Object.entries(fieldAliases)) {
    for (const alias of aliases) aliasMap[normalizeHeader(alias)] = field
  }
  const columns = Object.create(null)
  const duplicateHeaders = []
  Array.from(headerRow.children).forEach((cell, index) => {
    const field = aliasMap[normalizeHeader(cell.textContent)]
    if (!field) return
    if (Object.prototype.hasOwnProperty.call(columns, field)) duplicateHeaders.push(field)
    else columns[field] = index
  })
  for (const field of duplicateHeaders) issue('HEADER_CONFLICT', { field })
  for (const field of Object.keys(fieldAliases)) {
    if (!Object.prototype.hasOwnProperty.call(columns, field)) issue('HEADER_MISSING', { field })
  }

  const rowElements = Array.from(table.querySelectorAll('tbody tr'))
  const visibleRowElements = rowElements.filter(visible)
  result.truncation.dom_rows = rowElements.length
  result.truncation.visible_rows = visibleRowElements.length
  result.truncation.hidden_rows = rowElements.length - visibleRowElements.length
  result.truncation.pagination_controls = root.querySelectorAll('[aria-label*="下一頁"], [aria-label*="Next page"]').length
  if (rowElements.length === 0) issue('TABLE_EMPTY')
  if (result.truncation.hidden_rows > 0) issue('HIDDEN_TABLE_ROWS', { count: result.truncation.hidden_rows })

  const cellText = cell => normalize(cell ? cell.textContent : '')
  const runLines = cell => {
    const lines = ['']
    const visit = node => {
      if (node.nodeType === 3) {
        lines[lines.length - 1] += node.nodeValue || ''
        return
      }
      if (node.nodeType !== 1) return
      if (node.nodeName === 'BR') {
        lines.push('')
        return
      }
      for (const child of node.childNodes) visit(child)
    }
    if (cell) for (const child of cell.childNodes) visit(child)
    return lines.map(normalize)
  }
  const displayLabel = cell => {
    if (!cell) return { display: null, name: null, id: null }
    let directText = ''
    for (const child of cell.childNodes) {
      if (child.nodeType === 3) directText += child.nodeValue || ''
      else if (child.nodeType === 1) break
    }
    const display = normalize(directText)
    const match = /^(.+?)\s+\(([^()]+)\)$/.exec(display)
    return match
      ? { display, name: normalize(match[1]), id: normalize(match[2]) }
      : { display: display || null, name: null, id: null }
  }

  const identityIndexes = new Map()
  const identityFields = ['strategy_version', 'execution_version', 'dataset_identity']
  const metrics = ['rank', 'successes', 'evaluated', 'missing', 'rate', 'baseline', 'delta', 'structural_gain', 'predictive_gain']
  for (const [rowIndex, row] of visibleRowElements.entries()) {
    const cells = Array.from(row.children).filter(cell => cell.nodeName === 'TD' || cell.nodeName === 'TH')
    const cellFor = field => {
      const index = columns[field]
      return index === undefined ? null : cells[index] || null
    }
    const strategyCell = cellFor('strategy')
    const parsedLabel = displayLabel(strategyCell)
    if (!parsedLabel.name || !parsedLabel.id) issue('STRATEGY_DISPLAY_UNPARSEABLE', { row: rowIndex })

    const runCell = cellFor('run')
    const separatedRun = runLines(runCell)
    const runId = separatedRun[0] || null
    const scopeStatus = separatedRun[1] || null
    if (!runId) issue('RUN_ID_MISSING', { row: rowIndex })
    if (!scopeStatus) issue('SCOPE_STATUS_MISSING', { row: rowIndex })

    const ticketCell = cellFor('ticket_count')
    const ticketDisplay = ticketCell ? cellText(ticketCell) : null
    let ticketState = 'VALUE_VISIBLE'
    if (columns.ticket_count === undefined) ticketState = 'MISSING_HEADER'
    else if (!ticketCell) ticketState = 'MISSING_CELL'
    else if (ticketDisplay === 'UNKNOWN') ticketState = 'UNKNOWN_VISIBLE'
    else if (ticketDisplay === '—' || ticketDisplay === '–') ticketState = 'NOT_AVAILABLE_VISIBLE'
    else if (!/^\d+$/.test(ticketDisplay)) ticketState = 'INVALID_VISIBLE'
    if (ticketState.startsWith('MISSING') || ticketState === 'INVALID_VISIBLE') {
      issue('TICKET_COUNT_' + ticketState, { row: rowIndex })
    }

    const item = {
      strategy: parsedLabel.display,
      strategy_id: parsedLabel.id,
      strategy_name: parsedLabel.name,
      strategy_version: cellText(cellFor('strategy_version')) || null,
      execution_version: cellText(cellFor('execution_version')) || null,
      dataset_identity: cellText(cellFor('dataset_identity')) || null,
      run_id: runId,
      scope_status: scopeStatus,
      scope_annotations: separatedRun.slice(2).filter(Boolean),
      ticket_count: ticketDisplay,
      ticket_count_state: ticketState,
      annotations: {
        unregistered: Array.from(strategyCell ? strategyCell.querySelectorAll('strong') : [])
          .some(element => normalize(element.textContent) === '未登記'),
        alias: Boolean(strategyCell && strategyCell.querySelector('[data-testid="merged-alias"]')),
        structural_original: Boolean(strategyCell && strategyCell.querySelector('[data-testid="structural-original"]')),
        has_structural_variant: Boolean(strategyCell && strategyCell.querySelector('[data-testid="has-structural"]')),
      },
    }
    for (const field of metrics) {
      if (columns[field] === undefined) item[field] = null
      else item[field] = cellText(cellFor(field)) || null
      if (columns[field] !== undefined && !cellFor(field)) issue('CELL_MISSING', { row: rowIndex, field })
    }
    for (const field of identityFields) {
      if (columns[field] === undefined) item[field] = null
      else item[field] = cellText(cellFor(field)) || null
      if (columns[field] !== undefined && !cellFor(field)) issue('CELL_MISSING', { row: rowIndex, field })
    }
    const identity = JSON.stringify([
      item.strategy_id, item.strategy_version, item.execution_version, item.dataset_identity,
      item.run_id, item.scope_status, item.ticket_count,
    ])
    if (identityIndexes.has(identity)) {
      const prior = identityIndexes.get(identity)
      issue('DUPLICATE_VISIBLE_IDENTITY', { rows: [prior, rowIndex] })
    } else identityIndexes.set(identity, rowIndex)
    result.items.push(item)
  }

  result.truncation.captured_rows = result.items.length
  if (result.truncation.pagination_controls > 0) issue('PAGINATION_PRESENT')
  if (result.issues.length === 0) result.status = 'PASS'
  return result
}
