'use strict';

(() => {
  const el = id => document.getElementById(id);
  const bridge = window.chrome && window.chrome.webview;
  const pending = new Map();
  let sequence = 0;
  let state = null;
  let active = false;
  let activeOperation = null;
  let operationStarted = 0;
  let cooldownUntil = 0;
  let pausedOperation = null;
  let varianceSource = null;
  let profileInitialized = false;
  let initialStateReceived = false;
  let formOpen = true;
  let renderedSource = null;
  let renderedReview = null;
  let acceptedReview = null;
  let approvalReview = null;
  let paymentApproval = null;
  let renderedPayment = null;
  let renderedBilling = null;
  let renderedEcm = null;
  let ecmSource = null;
  let ecmApproval = null;
  let progressContract = null;
  let displayedSteps = 0;
  const paymentLabels = {finance:'Finance', 'management-fee':'Management Fee', 'comprehensive-insurance':'Comprehensive Insurance'};
  const payeeLabels = {finance:'Financier', 'management-fee':'INTERNAL', 'comprehensive-insurance':'Insurance provider'};
  const insuranceComponents = {INS:'Premium', FSL:'Fire services levy', INSFEE:'Broker fee', ISD:'Stamp duty'};
  const insuranceClassCodes = {'100009':'INS', '100068':'FSL', '100069':'INSFEE', '100082':'ISD'};
  const busyLabels = {
    sign_in:'Connecting to Catch-e…', sign_in_saved:'Connecting to Catch-e…',
    load_contract:'Loading the contract from Catch-e…', review_setup:'Checking contract and billing details…',
    apply_setup:'Applying approved setup…', confirm_lease:'Refreshing Catch-e after the Lease change…',
    review_payment:'Checking payment sources and arrangements…', apply_payment:'Creating the arrangement and verifying the schedule…',
    review_ecm:'Reading FBT years and saved ECM budgets…', preview_ecm_update:'Checking the selected Lease budget periods…',
    review_payment_variances:'Reading saved payment variances…',
    review_payroll:'Preparing payroll advice…', save_payroll_pdf:'Exporting reviewed Payroll Advice PDF…',
    apply_ecm_update:'Applying and verifying the selected Lease budget changes…'
  };
  const inputFields = {
    settlementDate: ['settlement-date', 'settlement-source', 'Current Catch-e contract start', 'Enter settlement date'],
    billingDate: ['billing-date', 'billing-source', 'Current Catch-e billing date', 'Enter the client’s first scheduled billing date'],
    financeReference: ['finance-reference', 'reference-source', 'Current Catch-e finance reference', 'Enter actual reference · up to 18 characters']
  };

  function send(operation) {
    if (!bridge) return Promise.reject(new Error('Open Post Ripper using its Windows launcher.'));
    const id = ++sequence;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        pending.delete(id);
        reject(new Error('The desktop request is taking longer than expected. Wait for it to finish and refresh the contract.'));
      }, operation.op === 'apply_ecm_update' ? 1800000 : 300000);
      pending.set(id, {resolve, reject, timer});
      bridge.postMessage({id, ...operation});
    });
  }

  if (bridge) bridge.addEventListener('message', event => {
    const reply = event.data;
    if (!reply || !Number.isSafeInteger(reply.id)) return;
    const promise = pending.get(reply.id);
    if (!promise) return;
    pending.delete(reply.id);
    clearTimeout(promise.timer);
    promise.resolve(reply);
  });

  function setText(id, value) { el(id).textContent = value; }
  function showError(id, message) { el(id).textContent = message || ''; el(id).hidden = !message; }
  function renderCooldown() {
    const remaining = Math.max(0, Math.ceil((cooldownUntil - performance.now()) / 1000));
    const elapsed = remaining === 0 && cooldownUntil > 0;
    if (elapsed) cooldownUntil = 0;
    const formatted = Math.floor(remaining / 60) + 'm ' + String(remaining % 60).padStart(2, '0') + 's';
    showError('catch-e-cooldown', remaining ? 'Catch-e requests paused. Try again in ' + formatted + '.' : '');
    el('resume-catch-e').hidden = !pausedOperation;
    el('resume-catch-e').disabled = active;
    return elapsed;
  }
  function formatDate(value) {
    if (!value) return 'Not set';
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
    const [year, month, day] = value.split('-');
    const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
    return day + ' ' + months[Number(month)-1] + ' ' + year;
  }
  function display(value, kind) {
    if (value === null || value === undefined || value === '') return 'Not set';
    if (kind === 'date') return formatDate(value);
    const labels = {'eft':'EFT', 'advance':'Advance', 'arrears':'Arrears', 'active':'Active', 'inactive':'Inactive'};
    return Object.hasOwn(labels, value) ? labels[value] : String(value);
  }
  function cell(row, value, tag = 'td') {
    const node = document.createElement(tag);
    node.textContent = value;
    row.appendChild(node);
    return node;
  }

  function facts(entries, className = 'approval-facts') {
    const list = document.createElement('dl');
    list.className = className;
    for (const [label, value] of entries) {
      const pair = document.createElement('div');
      cell(pair, label, 'dt');
      cell(pair, value, 'dd');
      list.appendChild(pair);
    }
    return list;
  }

  function paymentAmounts(rows, detail, finance) {
    rows.replaceChildren();
    const amounts = finance ? [['First payment', detail.firstNet, detail.firstGst]] : [];
    if (detail.components) {
      for (const [code, label] of Object.entries(insuranceComponents)) amounts.push([label, ...detail.components[code]]);
      amounts.push(['Total each payment', detail.regularNet, detail.regularGst]);
    } else if (!finance || detail.actual > 1) {
      amounts.push([finance ? 'Regular payments' : 'Each payment', detail.regularNet, detail.regularGst]);
    }
    for (const [label, net, gst] of amounts) {
      const row = rows.insertRow();
      cell(row, label, 'th').scope = 'row';
      cell(row, '$' + net);
      cell(row, '$' + gst);
    }
  }

  function renderRecord(record) {
    setText('identity-title', 'Contract ' + record.id + (record.quoteId ? ' · Quote ' + record.quoteId : ''));
    setText('driver-name', record.driverName || 'Name unavailable');
    setText('employer-name', record.employerName || 'Employer ' + record.employerId + ' · name unavailable');
    setText('vehicle-name', record.vehicle || 'Vehicle details unavailable');
    setText('vehicle-term', (record.registration || 'Registration not set') + ' · ' + (record.term === null ? 'Term unavailable' : record.term + ' months'));
    setText('billing-state', record.billingStarted === 'no' ? 'Billing not started' : record.billingStarted === 'yes' ? 'Billing started' : 'Billing state unavailable');
    el('billing-state').classList.toggle('needs-attention', record.billingStarted !== 'no');
    el('insurance-follow-up').hidden = !record.insuranceFollowUp;
    if (record.insuranceFollowUp) {
      const smartDrive = record.insuranceFollowUp === 'provider-arranged';
      setText('insurance-title', smartDrive ? 'Provider-arranged insurance' : 'Check quoted insurer');
      setText('insurance-note', smartDrive ? 'The linked quote includes provider cover. Review the insurance schedule after Management Fee.'
                                         : 'The linked quote includes insurer-arranged cover. Confirm the supplier in Catch-e.');
    }
    for (const [key, [input, source, prefill, missing]] of Object.entries(inputFields)) {
      el(input).value = record.inputs[key] || '';
      setText(source, record.inputs[key] ? prefill : missing);
    }
    renderArrangements(record.arrangements);
    el('issues-list').replaceChildren();
    for (const message of record.issues) { const item = document.createElement('li'); item.textContent = message; el('issues-list').appendChild(item); }
    el('issues-section').hidden = record.issues.length === 0;
  }

  function renderReview(record, review) {
    if (state.paymentsEnabled) el('setup-breakdown').open = false;
    setText('review-title', review ? 'Setup review' : 'Current setup');
    setText('review-note', review ? (state.readOnly ? 'Local proposal · Read-only' : 'Order, Billing, Vehicle and Finance')
      : 'Confirm the settlement details and select Review setup');
    el('core-review-actions').hidden = !review || state.readOnly;
    el('core-apply').hidden = !review?.coreReady;
    el('core-apply').disabled = active || !!state.busy;
    setText('core-apply', review?.billingCorrection ? 'Review billing correction' : 'Apply core setup');
    setText('core-review-status', review?.coreReady ?
      (review.billingCorrection ? 'Billing correction ready for review' : 'Core setup ready for approval') : review?.coreUnavailable || '');
    el('proposed-heading').hidden = !review;
    el('review-gates').hidden = !review;
    el('variance-section').hidden = !review;
    const blockers = el('review-blockers');
    blockers.replaceChildren();
    if (review) {
      for (const message of review.blockers) {
        const item = document.createElement('li');
        item.textContent = message;
        blockers.appendChild(item);
      }
    }
    const rows = el('setup-rows');
    rows.replaceChildren();
    let group = '';
    for (const item of review ? review.rows : record.rows) {
      if (item.section !== group) {
        group = item.section;
        const header = document.createElement('tr');
        header.className = 'group-heading';
        const label = cell(header, group, 'th'); label.colSpan = review ? 4 : 3;
        rows.appendChild(header);
      }
      const row = document.createElement('tr');
      cell(row, item.label).className = 'field-name';
      cell(row, display(item.value, item.kind));
      if (review) {
        const proposed = cell(row, item.proposed === null ? '' : display(item.proposed, item.kind));
        if (item.state !== 'Proposed' && item.state !== 'Context') {
          const status = document.createElement('small');
          status.textContent = item.state;
          status.className = 'row-status';
          if (item.state === 'Already correct') status.classList.add('verified');
          if (!['Already correct', 'Preserve', 'Calculated by Catch-e'].includes(item.state)) status.classList.add('needs-attention');
          proposed.appendChild(status);
        }
      }
      cell(row, item.source);
      rows.appendChild(row);
    }
    const varianceRows = el('variance-rows');
    varianceRows.replaceChildren();
    for (const group of review?.paymentGroups || []) {
      const row = document.createElement('tr');
      const title = cell(row, group.label);
      const status = document.createElement('small');
      status.textContent = group.message;
      status.className = 'row-status' + (group.attention ? ' needs-attention' : '');
      title.appendChild(status);
      cell(row, group.variance ? '$' + group.variance.budget : 'Unavailable');
      cell(row, group.variance ? '$' + group.variance.payments : 'Unavailable');
      const variance = cell(row, group.variance?.difference || 'Unavailable');
      if (group.variance) {
        variance.className = group.variance.preferred ? 'verified' : 'needs-attention';
        variance.firstChild.textContent = group.variance.difference[0] + '$' + group.variance.difference.slice(1);
      }
      varianceRows.appendChild(row);
    }
  }

  function renderArrangements(arrangements) {
    const payments = el('payment-rows'); payments.replaceChildren();
    const schedules = el('payment-schedules'); schedules.replaceChildren();
    el('payments-details').open = false;
    if (arrangements === null) {
      setText('payment-count', 'Unavailable');
      const row = document.createElement('tr'); const label = cell(row, 'Payment arrangements could not be verified.'); label.colSpan = 6; payments.appendChild(row);
    } else {
      const current = arrangements.filter(item => item.status === 'active').length;
      setText('payment-count', current + ' active · ' + (arrangements.length-current) + ' inactive');
      if (!arrangements.length) {
        const row = document.createElement('tr'); const label = cell(row, 'No active or inactive payment arrangements.'); label.colSpan = 6; payments.appendChild(row);
      }
      for (const item of arrangements) {
        const row = document.createElement('tr');
        for (const value of [item.type, display(item.status), item.interval || 'Unavailable', display(item.periods), display(item.deferred), formatDate(item.firstDue)]) cell(row, value);
        payments.appendChild(row);
        if (!item.scheduleRequested) continue;
        const details = document.createElement('details');
        const summary = document.createElement('summary');
        summary.textContent = item.type + ' schedule · ' + (item.schedule ? item.schedule.length + ' lines' : 'Unavailable');
        details.appendChild(summary);
        const meta = document.createElement('p');
        meta.className = 'field-note';
        meta.textContent = 'Supplier ' + (item.supplier || 'unavailable') + ' · Final due ' + formatDate(item.finalDue);
        details.appendChild(meta);
        if (item.schedule?.length) {
          details.appendChild(scheduleTable(item.schedule, item.type === paymentLabels['comprehensive-insurance']));
        }
        schedules.appendChild(details);
      }
    }
  }

  function scheduleTable(schedule, insurance = false) {
    const container = document.createElement('div'); container.className = 'setup-table schedule-table';
    const table = document.createElement('table');
    const header = table.createTHead().insertRow();
    for (const heading of ['Period', 'Due', ...(insurance ? ['Component'] : []), 'Net', 'GST', 'Status']) cell(header, heading, 'th').scope = 'col';
    const lines = table.createTBody();
    for (const line of schedule) {
      const row = lines.insertRow();
      const component = insurance ? [insuranceComponents[line.classCode || insuranceClassCodes[line.classId]] || display(line.classId)] : [];
      for (const value of [display(line.period), formatDate(line.date), ...component, line.net ?? 'Unavailable',
                           line.gst ?? 'Unavailable', display(line.status)]) cell(row, value);
    }
    container.appendChild(table);
    return container;
  }

  function renderPayment(review, busy) {
    const panel = el('payment-review-panel');
    panel.hidden = !review;
    el('payment-apply').hidden = !review?.ready;
    el('payment-apply').disabled = busy;
    if (el('payment-approval').open && (!review?.ready || review.id !== paymentApproval)) el('payment-approval').close();
    const signature = review ? [review.id, review.ready, review.result?.state].join('/') : '';
    if (signature === renderedPayment) return;
    renderedPayment = signature;
    const body = el('payment-review-values'); body.replaceChildren();
    if (!review) return;
    setText('payment-review-title', paymentLabels[review.type]);
    const line = (value, style) => {
      const node = document.createElement('p');
      node.textContent = value;
      if (style) node.className = style;
      body.appendChild(node);
    };
    const detail = review.result || review.proposal;
    const finance = review.type === 'finance';
    const insurance = review.type === 'comprehensive-insurance';
    body.appendChild(facts([
      ['Payee', payeeLabels[review.type] + ' · ' + detail.supplier],
      ['Frequency', detail.dueDay ? 'Monthly · day ' + detail.dueDay : 'Monthly'],
      ['First payment', formatDate(detail.firstDue)], ['Final payment', formatDate(detail.finalDue)]
    ]));
    line(detail.actual + ' payments · ' + detail.deferred + ' deferred · ' + detail.total + ' total periods', 'approval-count');
    if (review.result) {
      const result = review.result;
      const statuses = {verified:'Arrangement verified', existing:'Matching arrangement already present', recovered:'Arrangement recovered and verified'};
      setText('payment-review-status', review.created ? 'Created and verified' : statuses[result.state] || 'Arrangement found');
      el('payment-review-status').classList.add('verified');
      line('Arrangement ' + result.structureId + ' · $' + result.net + ' total net · $' + result.gst + ' total GST');
      const variance = result.variance;
      const signed = variance.difference[0] + '$' + variance.difference.slice(1);
      line('Net variance ' + signed + (variance.preferred ? ' · within range' : ' · outside the preferred ±$1.00 range'),
           variance.preferred ? 'verified' : 'needs-attention');
      const schedule = document.createElement('details');
      const summary = document.createElement('summary');
      summary.textContent = 'Generated schedule · ' + result.actual + ' payments';
      schedule.append(summary, scheduleTable(result.schedule, insurance));
      body.appendChild(schedule);
    } else {
      setText('payment-review-status', review.notice || (review.ready ? 'Ready for approval' : 'Creating and verifying…'));
      el('payment-review-status').classList.remove('verified');
      const table = document.createElement('table');
      table.className = 'approval-amounts';
      table.setAttribute('aria-label', 'Amounts per payment');
      const headings = table.createTHead().insertRow();
      for (const label of ['Payment', 'Net', 'GST']) cell(headings, label, 'th').scope = 'col';
      paymentAmounts(table.createTBody(), detail, finance);
      body.appendChild(table);
    }
  }

  function renderProgress(record, result, leaseConfirmed) {
    const operation = activeOperation;
    const message = busyLabels[operation];
    const panel = el('setup-progress');
    const bar = el('progress-bar');
    panel.hidden = !state.paymentsEnabled || !(record || result || message);
    if (panel.hidden) return;
    const configured = record?.paymentsEligible || result?.state === 'Core setup verified';
    const insuranceRequired = record?.insuranceFollowUp === 'provider-arranged';
    const totalSteps = insuranceRequired ? 8 : 7;
    const verified = state.verifiedPayments || [];
    let steps = configured ? (leaseConfirmed ? 5 + verified.length : 2)
      : (result?.verified.length ?? (state.review?.coreResuming ? 2 : 0)) +
        (operation === 'confirm_lease' && result?.state === 'Working' ? 1 : 0);
    const next = ['Review and apply Order and Billing', 'Billing', 'Confirm Lease Overridden in Catch-e', 'Vehicle dates',
                  'Finance setup', 'Review and verify the Finance arrangement', 'Review and verify Management Fee',
                  ...(insuranceRequired ? ['Review and verify Comprehensive Insurance'] : []), 'Core setup and payments verified'];
    let status = message || next[steps];
    if (operation === 'apply_setup' && steps < 2) status = steps === 0 ? 'Applying and verifying Order status…' : 'Applying and verifying Billing…';
    if (operation === 'confirm_lease' && steps >= 3) status = steps === 3 ? 'Applying and verifying Vehicle dates…' : 'Applying and verifying Finance setup…';
    if (message && performance.now() - operationStarted > 12000) status += ' Waiting for Catch-e.';
    if (!message && result?.error) status = 'Setup paused. Check the error below.';
    if (!message && result?.state === 'Core setup verified' && record && !record.paymentsEligible) {
      status = 'Core setup verified. The refreshed contract is unavailable for payments.';
    }
    const target = el('contract-id').value.trim();
    if (target !== progressContract) {
      progressContract = target;
      displayedSteps = 0;
    }
    if (message) steps = Math.max(steps, displayedSteps);
    displayedSteps = steps;
    bar.setAttribute('aria-valuemax', totalSteps);
    bar.setAttribute('aria-valuenow', steps);
    bar.style.setProperty('--progress', (steps / totalSteps * 100) + '%');
    panel.dataset.busy = String(!!message);
    setText('progress-count', steps + ' of ' + totalSteps + ' steps');
    if (el('progress-status').textContent !== status) setText('progress-status', status);
  }

  function renderNextPayment(record, payment, busy, leaseConfirmed) {
    const panel = el('manual-panel');
    if (!state.paymentsEnabled) return;
    panel.hidden = !record.paymentsEligible;
    if (panel.hidden) return;
    const financeDone = state.verifiedPayments.includes('finance');
    const feeDone = state.verifiedPayments.includes('management-fee');
    const insuranceUnknown = record.insuranceFollowUp === 'check-insurer';
    const insuranceRequired = record.insuranceFollowUp === 'provider-arranged';
    const insuranceDone = state.verifiedPayments.includes('comprehensive-insurance');
    const insuranceNext = insuranceRequired && !insuranceDone;
    const inReview = !!payment && !payment.result;
    panel.hidden = inReview && !payment.notice;
    const title = !leaseConfirmed ? 'Confirm Lease Overridden' : !financeDone ? 'Next · Finance payments'
      : !feeDone ? 'Next · Management Fee' : insuranceNext ? 'Next · Comprehensive Insurance' : insuranceUnknown ? 'Insurance needs review' : 'Payment schedules verified';
    const note = !leaseConfirmed ? 'In Catch-e, open Lease → Vary, untick Overridden and select Save.'
      : !financeDone ? 'Review the Finance arrangement and its payment schedule.'
        : !feeDone ? 'Finance is verified. Review the Management Fee arrangement.'
          : insuranceNext ? 'Management Fee is verified. Review the provider payment schedule.'
            : insuranceRequired ? 'Finance, Management Fee and Comprehensive Insurance schedules are verified.'
              : 'Finance and Management Fee schedules are verified.';
    setText('manual-title', title);
    setText('manual-instructions', note);
    panel.classList.toggle('workflow-complete', feeDone && !insuranceNext && !insuranceUnknown);
    el('reload-contract').hidden = true;
    el('confirm-payment-lease').hidden = leaseConfirmed;
    el('confirm-payment-lease').disabled = busy;
    el('review-finance').hidden = !leaseConfirmed || financeDone;
    el('review-finance').disabled = busy || !leaseConfirmed || financeDone;
    el('review-fee').hidden = !leaseConfirmed || !financeDone || feeDone;
    el('review-fee').disabled = busy || !leaseConfirmed || !financeDone || feeDone;
    el('review-insurance').hidden = !leaseConfirmed || !feeDone || !insuranceNext;
    el('review-insurance').disabled = busy || el('review-insurance').hidden;
  }

  function ecmTable(caption, headings, rows) {
    const wrapper = document.createElement('div');
    wrapper.className = 'setup-table';
    const table = document.createElement('table');
    table.createCaption().textContent = caption;
    const header = table.createTHead().insertRow();
    headings.forEach(label => cell(header, label, 'th').scope = 'col');
    const body = table.createTBody();
    for (const values of rows) {
      const row = body.insertRow();
      values.forEach(value => cell(row, value));
    }
    wrapper.appendChild(table);
    return wrapper;
  }

  function renderPayroll(record, busy, networkBusy) {
    const panel = el('payroll-panel');
    panel.hidden = !record?.inputs.settlementDate;
    el('choose-payroll').disabled = networkBusy;
    const review = !panel.hidden && state.payrollReview?.sourceVersion === record.sourceVersion ? state.payrollReview : null;
    const view = el('payroll-values');
    view.replaceChildren();
    setText('payroll-help', review ? review.filename + ' · Select the workbook again if the saved Lease figures change.'
      : 'Generate and populate one Payroll Advice in Catch-e, then select the saved .xlsx file.');
    if (!review) return;
    const dollars = value => Number(value).toLocaleString('en-AU', {style:'currency', currency:'AUD'});
    for (const advice of review.advices) {
      const heading = document.createElement('h3');
      heading.textContent = advice.label;
      const description = document.createElement('p');
      description.className = 'field-note';
      const basis = advice.statutory ? advice.daysHeld + ' days held · ' + dollars(advice.annualEcm) + ' total ECM · FBT checked'
        : advice.evExempt ? 'FBT-exempt EV · zero ECM' : 'Zero ECM';
      description.textContent = advice.count + ' billings · ' + basis;
      const save = document.createElement('button');
      save.type = 'button';
      save.className = 'button-primary';
      save.disabled = busy;
      save.textContent = 'Save ' + advice.label + ' PDF';
      save.addEventListener('click', () => {
        showError('payroll-notice', '');
        run({op:'save_payroll_pdf', reviewId:review.id, year:advice.year}, 'payroll-error');
      });
      const actions = document.createElement('div');
      actions.className = 'review-actions';
      actions.appendChild(save);
      view.append(heading, description, ecmTable('Amounts per billing',
        ['First billing', 'Billings', 'Pre-tax deduction', 'LCC included', 'Post-tax ECM', 'Total deductions', 'Lease invoice'],
        advice.rates.map(rate => [formatDate(rate.from), rate.count, dollars(rate.preTax), dollars(rate.lcc),
          dollars(rate.postTax), dollars(rate.total), dollars(rate.invoice)])), actions);
    }
  }

  function showPaymentVariances(results) {
    const view = el('payment-variance-values');
    view.replaceChildren();
    for (const result of results) {
      const section = document.createElement('section');
      cell(section, paymentLabels[result.kind], 'h3');
      const variance = result.variance;
      if (variance) section.appendChild(facts([['Life billing budget', '$' + variance.budget],
        ['Life payments', '$' + variance.payments], ['Net variance', variance.difference]]));
      if (result.notice) cell(section, result.notice, 'p');
      if (result.adjustments.length) section.appendChild(ecmTable('Proposed net budget adjustments',
        ['From', 'Through', 'Billings', 'Per billing'],
        result.adjustments.map(row => [formatDate(row.from), formatDate(row.through), row.count, row.netChange])));
      view.appendChild(section);
    }
  }

  function renderEcm(record, busy) {
    const panel = el('ecm-panel');
    const view = el('ecm-review-values');
    panel.hidden = !record?.inputs.settlementDate;
    el('review-ecm').disabled = busy;
    const review = !panel.hidden && state.ecmReview?.sourceVersion === record.sourceVersion ? state.ecmReview : null;
    const updateForm = el('ecm-update-form');
    const period = el('ecm-period');
    updateForm.hidden = !review?.billingPeriods?.length;
    el('ecm-payroll-confirmation').hidden = !!review?.payrollVerified || !review?.canUpdate;
    el('ecm-lease-confirmed').closest('label').hidden = !review?.canUpdate;
    if (ecmSource !== (record?.sourceVersion ?? null)) {
      ecmSource = record?.sourceVersion ?? null;
      period.value = '';
      el('ecm-scope').value = 'period';
      el('ecm-lease-confirmed').checked = el('ecm-payroll-confirmed').checked = false;
      showError('ecm-notice', '');
    }
    if (el('ecm-approval').open && (!record || state.ecmUpdate?.id !== ecmApproval)) el('ecm-approval').close();
    if (renderedEcm === review) {
      updateEcmSelection(review, busy);
      return;
    }
    const previous = period.value;
    period.replaceChildren();
    for (const row of review?.billingPeriods || []) {
      const option = new Option(row.period + ' · ' + formatDate(row.date) + (row.future ? '*' : ''), row.period);
      option.disabled = !row.assessed;
      period.appendChild(option);
    }
    if ([...period.options].some(option => option.value === previous && !option.disabled)) period.value = previous;
    updateEcmSelection(review, busy);
    renderedEcm = review;
    view.replaceChildren();
    setText('review-ecm', review ? 'Refresh ECM and FBT' : 'Review ECM and FBT');
    if (!review) return;
    const money = value => value == null ? 'Unavailable' : value.startsWith('-') ? '−$' + value.slice(1) : '$' + value;
    const netGst = (net, gst) => money(net) + ' net / ' + money(gst) + ' GST';
    const contribution = pair => pair ? netGst(pair.net, pair.gst) : 'Unavailable';
    const clearing = pair => pair ? netGst(pair.clearingNet, pair.clearingGst) : 'Unavailable';
    const status = document.createElement('p');
    status.textContent = [review.status, review.pairStatus].filter(Boolean).join(' · ');
    view.appendChild(status);
    if (review.dateSource) {
      const basis = document.createElement('p');
      basis.className = 'field-note';
      const gst = review.gstFlag === 'yes' ? 'GST on ECM applies' : review.gstFlag === 'no' ? 'GST on ECM is off' : 'GST setting unavailable';
      basis.textContent = review.dateSource + ' · ' + gst;
      view.appendChild(basis);
      view.appendChild(ecmTable('Contribution required by FBT year',
        ['FBT year ending', 'Vehicle FBT value', 'Days held', 'Remaining pays', 'Gross target', 'Gross to allocate'],
        review.years.map(year => [formatDate(year.ending), money(year.fbtValue), year.coveredDays + ' / ' + year.yearDays,
          year.remainingPays, money(year.target), money(year.remaining)])));
      for (const year of review.years) {
        if (!year.periods.length && !year.notes.length) continue;
        const dates = document.createElement('details');
        const summary = document.createElement('summary');
        summary.textContent = formatDate(year.ending) + ' · ' + (year.notes[0] || year.remainingPays + ' remaining pays');
        dates.appendChild(summary);
        if (year.periods.length) {
          dates.appendChild(facts([
            ['Days held', formatDate(year.fromDate) + ' to ' + formatDate(year.through)],
            ['Statutory rate', year.ratePercent == null ? 'Unavailable' : year.ratePercent + '%']
          ]));
          dates.appendChild(ecmTable('Proposed Lease budget amounts',
            ['Period', 'Pay date', 'Gross deduction', 'Saved employee contribution', 'Proposed employee contribution', 'Proposed ECM clearing'],
            year.periods.map(row => [row.period, formatDate(row.date), money(row.gross), contribution(row.saved),
              contribution(row.proposed), clearing(row.proposed)])));
        }
        view.appendChild(dates);
      }
      const update = document.createElement('p');
      update.className = 'field-note';
      const count = review.updates.length;
      update.textContent = count + ' billing ' + (count === 1 ? 'period has' : 'periods have') +
        ' a proposed Lease budget change.';
      view.appendChild(update);
    }
    const fbt = ecmTable('Catch-e FBT cross-check', ['FBT year ending', 'Budget YTD', 'Actual YTD', 'Result'],
      review.years.map(row => {
        const [first, second] = row.shortfalls;
        const positive = second ? 'Budget and actual shortfall' : first === 'budget' ? 'Budget shortfall' : 'Actual shortfall';
        const result = review.evExempt ? (row.incomplete ? 'Reporting data incomplete' : 'Exempt EV · reportable values')
          : first ? positive + (row.incomplete ? ' · partial data' : '')
          : row.incomplete ? 'FBT result incomplete' : 'No positive balance';
        return [formatDate(row.ending), money(row.budget), money(row.actual), result];
      }));
    for (const [index, row] of [...fbt.querySelectorAll('tbody tr')].entries()) {
      const check = review.years[index];
      if (check.shortfalls.includes('budget')) row.cells[1].classList.add('needs-attention');
      if (check.shortfalls.includes('actual')) row.cells[2].classList.add('needs-attention');
      row.cells[3].classList.add(check.shortfalls.length || check.incomplete ? 'needs-attention' : 'verified');
    }
    view.insertBefore(fbt, status.nextSibling);
    const basis = document.createElement('p');
    basis.className = 'field-note';
    basis.textContent = review.evExempt ? 'Catch-e reports these EV figures for reporting purposes. This treatment requires zero ECM.'
      : 'A positive Catch-e fringe benefit indicates a post-tax shortfall on the reported basis. Catch-e describes both figures as year to date.';
    fbt.after(basis);
    if (review.issues.length) {
      const list = document.createElement('ul');
      list.className = 'issues-list';
      for (const issue of review.issues) cell(list, issue, 'li');
      view.appendChild(list);
    }
  }

  function updateEcmSelection(review, busy) {
    const period = Number(el('ecm-period').value);
    const scope = el('ecm-scope').value;
    const selected = review?.billingPeriods?.find(row => row.period === period);
    const targets = selected ? review.billingPeriods.filter(row => row.period >= period &&
      (scope === 'future' || (scope === 'year' ? row.year === selected.year : row.period === period))) : [];
    const targetPeriods = new Set(targets.map(row => row.period));
    const changes = review?.updates.filter(row => targetPeriods.has(row.period)).length || 0;
    const unavailable = targets.some(row => !row.assessed);
    const hint = unavailable ? 'Some selected periods need billing or payroll verification. '
      : selected && changes ? changes + ' proposed ' + (changes === 1 ? 'change' : 'changes') + ' from ' + formatDate(selected.date) + '. '
      : selected ? 'The saved amounts match the selection. ' : '';
    setText('ecm-period-help', hint + '* Upcoming Lease billing. Subsequent FBT years use their own calculated ECM amounts.');
    for (const id of ['ecm-period', 'ecm-scope', 'ecm-lease-confirmed', 'ecm-payroll-confirmed']) el(id).disabled = busy;
    el('preview-ecm-update').hidden = !review?.canUpdate;
    el('preview-ecm-update').disabled = busy || unavailable || !selected?.assessed || !changes || !el('ecm-lease-confirmed').checked ||
      !(review?.payrollVerified || el('ecm-payroll-confirmed').checked);
  }

  function showEcmApproval(update) {
    ecmApproval = update.id;
    setText('ecm-approval-target', update.environment.toUpperCase() + ' · Contract ' + update.contractId + ' · Quote ' + update.quoteId + ' · ' + update.account);
    const dates = update.first.date === update.last.date ? formatDate(update.first.date)
      : formatDate(update.first.date) + ' to ' + formatDate(update.last.date);
    setText('ecm-approval-scope', dates + ' · ' + update.requests.length +
      (update.requests.length === 1 ? ' update · ' : ' updates · ') + update.dateSource);
    const values = el('ecm-approval-values');
    const money = amount => (amount < 0 ? '−$' : '$') + Math.abs(amount).toFixed(2);
    const pair = row => money(row.amount_net) + ' net / ' + money(row.amount_gst) + ' GST';
    values.replaceChildren(ecmTable('Updates to existing Lease budget rows',
      ['Period and item', 'Billing date', 'FBT year ending', 'Employee Contribution', 'ECM Clearing'],
      update.requests.map(({body, date, year}) => [body.billing_period + ' · ' + body.billing_period_item_no,
        formatDate(date), year, pair(body.budgets.ECM), pair(body.budgets.ECMC)])));
    const exact = document.createElement('details');
    cell(exact, 'Exact Catch-e requests', 'summary');
    cell(exact, update.requests.map(request => request.method + ' ' + request.path + '\n' + JSON.stringify(request.body, null, 2)).join('\n\n'), 'pre');
    values.appendChild(exact);
    el('ecm-approval').showModal();
  }

  function renderBillingCoverage(check, increaseReady, canReview, busy) {
    el('billing-coverage').hidden = !state.paymentsEnabled || !check;
    el('review-billing-increase').hidden = !increaseReady && !canReview;
    el('review-billing-increase').disabled = busy;
    setText('review-billing-increase', increaseReady ? 'Review billing increase' : 'Review setup for billing increase');
    if (!check) return;
    const signature = JSON.stringify([check, increaseReady, canReview]);
    if (signature === renderedBilling) return;
    renderedBilling = signature;
    setText('billing-coverage-title', check.state === 'initial' ? 'Initial billing' : 'Final billing check');
    const labels = {initial:'Initial setup', verified:'Verified', adjustment:'Additional billing needed', review:'Review required', unsupported:'Check unavailable'};
    setText('billing-coverage-state', increaseReady ? 'Increase ready for approval' : labels[check.state]);
    setText('billing-coverage-note', increaseReady ? 'Post Ripper will increase periodic billings from ' + check.savedCount +
      ' to ' + check.count + ' and add the final invoice on ' + formatDate(check.final) + ' once you approve.'
      : canReview ? check.message + ' Review setup to check and approve the increase.' : check.message);
    const details = el('billing-coverage-dates');
    details.replaceChildren();
    if (check.leaseEnd) {
      const needsAdjustment = check.state === 'adjustment';
      const counts = needsAdjustment ? check.savedCount + ' saved · ' + check.count + ' needed' : String(check.savedCount ?? 'Unavailable');
      const items = [['Final invoice', formatDate(check.savedFinal)], ['Contract End', formatDate(check.leaseEnd)],
                     ['Periodic billings', counts]];
      if (check.next) items.push(['Next scheduled invoice', formatDate(check.next)]);
      if (needsAdjustment && check.next !== check.final) items.push(['Expected final invoice', formatDate(check.final)]);
      details.appendChild(facts(items, 'billing-coverage-facts'));
    }
  }

  function render(next) {
    if (next && (!state || next.version >= state.version)) {
      state = next;
      cooldownUntil = next.cooldownSeconds > 0 ? performance.now() + next.cooldownSeconds * 1000 : 0;
    }
    if (!state) return;
    renderCooldown();
    if (!initialStateReceived) {
      if (state.contract) el('contract-id').value = state.contract.id;
      initialStateReceived = true;
    }
    if (!profileInitialized && state.profile) {
      el('profile-environment').value = state.profile.environment;
      el('profile-client').value = state.profile.client_id;
      el('profile-username').value = state.profile.username;
      profileInitialized = true;
    }
    const connected = state.state === 'connected';
    const busy = active || !!state.busy;
    const networkBusy = busy || cooldownUntil > 0;
    if (connected) formOpen = false;
    if (state.state === 'lost') formOpen = true;
    const environment = state.profile && state.profile.environment;
    setText('stage-label', state.paymentsEnabled ? 'Stage 5 · Contract payments' : state.readOnly ? 'Stage 3 · Read-only' : 'Stage 4 · Core setup pilot');
    setText('environment', environment === 'live' ? 'LIVE' : environment === 'support' ? 'SUPPORT' : 'Not configured');
    el('environment').dataset.environment = environment || '';
    setText('connection-state', busy ? (state.busy === 'load_contract' ? 'Loading contract…' : 'Working…') : connected ? 'Connected to Catch-e' : state.state === 'lost' ? 'Session expired' : 'Not connected');
    el('connection-toggle').dataset.state = state.state;
    el('connection-toggle').disabled = busy || connected;
    el('connection-toggle').setAttribute('aria-expanded', String(formOpen));
    setText('connection-heading', connected ? 'Connected to Catch-e' : state.state === 'lost' ? 'Reconnect to Catch-e' : 'Connect to Catch-e');
    setText('connection-detail', connected ? environment.toUpperCase() + ' · ' + state.profile.username + (state.readOnly ? ' · Read-only access' : '') : 'Use your API password or a matching saved Windows login.');
    el('connection-form').hidden = !formOpen || connected;
    el('sign-out').hidden = !connected;
    el('sign-out').disabled = busy;
    el('connection-form').querySelectorAll('input,select,button').forEach(node => {
      node.disabled = (node.tagName === 'BUTTON' ? networkBusy : busy) || connected;
    });
    el('contract-id').disabled = !connected || busy;
    el('load-contract').disabled = !connected || networkBusy;
    setText('load-contract', busy && state.busy === 'load_contract' ? 'Loading…' : 'Load contract');
    el('theme-toggle').disabled = busy;
    document.documentElement.dataset.theme = state.theme;
    setText('theme-toggle', state.theme === 'dark' ? 'Light mode' : 'Dark mode');
    el('theme-toggle').setAttribute('aria-label', state.theme === 'dark' ? 'Switch to light appearance' : 'Switch to dark appearance');
    setText('notice', state.notice || '');
    const empty = el('empty-view').querySelector('p');
    empty.textContent = connected ? 'Enter a Contract ID to load its current Catch-e values.' : 'Sign in, then enter the Contract ID.';
    const record = state.contract;
    const matches = record && record.id === el('contract-id').value.trim();
    const result = state.coreResult?.contractId === el('contract-id').value.trim() ? state.coreResult : null;
    const increaseReady = !!(matches && state.review?.billingCorrection && state.review.id === acceptedReview &&
      state.review.sourceVersion === record.sourceVersion);
    const canReviewIncrease = !!(matches && state.paymentsEnabled && record.billingCheck?.state === 'adjustment' && !result?.error);
    renderBillingCoverage(result?.billingCheck || (matches ? record.billingCheck : null), increaseReady, canReviewIncrease, networkBusy);
    const waitingForLease = !!result && result.state === 'Waiting for Lease Overridden';
    const resumingCore = result?.state === 'Working' && activeOperation === 'confirm_lease';
    const leaseConfirmed = state.leaseConfirmed === el('contract-id').value.trim();
    renderProgress(matches ? record : null, result, leaseConfirmed);
    el('core-result').hidden = !result;
    setText('core-result-title', result ? 'Contract ' + result.contractId + ' · ' + result.state : '');
    setText('core-result-verified', result?.verified?.length ? 'Verified steps · ' + result.verified.join(', ') : '');
    const values = [];
    if (result?.contractEnd) values.push('Contract end ' + formatDate(result.contractEnd));
    if (result?.periodicBillings && result.verified.includes('Initial billing')) values.push(result.periodicBillings + ' periodic billings');
    if (result?.financeEnd) values.push('Finance end ' + formatDate(result.financeEnd));
    setText('core-result-values', values.join(' · '));
    setText('core-result-error', result?.error || '');
    el('core-lease-step').hidden = !waitingForLease;
    el('confirm-core-lease').disabled = networkBusy;
    el('contract-view').hidden = !matches || waitingForLease || resumingCore;
    el('empty-view').hidden = !!matches || !!result || busy;
    el('review-setup').disabled = networkBusy || !matches;
    el('reload-contract').disabled = networkBusy || !matches;
    for (const [input] of Object.values(inputFields)) el(input).disabled = busy || !matches;
    el('core-apply').disabled = networkBusy;
    if (el('core-approval').open && (!matches || !state.review?.coreReady || state.review.id !== approvalReview)) el('core-approval').close();
    const payment = matches && state.paymentReview?.sourceVersion === record.sourceVersion ? state.paymentReview : null;
    renderPayment(payment, networkBusy);
    el('payment-variance-preview').hidden = !matches;
    el('review-payment-variances').disabled = networkBusy || !matches;
    if (varianceSource !== (matches ? record.sourceVersion : null)) {
      varianceSource = matches ? record.sourceVersion : null;
      el('payment-variance-values').replaceChildren();
      showError('payment-variance-error', '');
    }
    renderEcm(matches ? record : null, networkBusy);
    renderPayroll(matches ? record : null, busy, networkBusy);
    el('payment-actions').hidden = !state.paymentsEnabled;
    if (!matches) {
      if (renderedSource !== null) {
        for (const [input, source] of Object.values(inputFields)) { el(input).value = ''; setText(source, ''); }
        for (const id of ['identity-title','driver-name','employer-name','vehicle-name','vehicle-term','billing-state','payment-count']) setText(id, '');
        for (const id of ['setup-rows','payment-rows','payment-schedules','issues-list','review-blockers','variance-rows']) el(id).replaceChildren();
      }
      renderedSource = renderedReview = acceptedReview = null;
      return;
    }
    const sourceChanged = renderedSource !== record.sourceVersion;
    if (sourceChanged) {
      renderRecord(record);
      renderedSource = record.sourceVersion;
    }
    if (state.paymentsEnabled) {
      const anchor = el('payment-error');
      if (anchor.nextElementSibling !== el('payment-review-panel')) {
        anchor.after(el('payment-review-panel'), el('manual-panel'));
      }
      renderNextPayment(record, payment, networkBusy, leaseConfirmed);
    }
    const review = state.review?.id === acceptedReview && state.review.sourceVersion === renderedSource ? state.review : null;
    if (sourceChanged || renderedReview !== (review?.id ?? null)) {
      renderReview(record, review);
      renderedReview = review?.id ?? null;
    }
  }

  function profile() {
    return {environment:el('profile-environment').value, client_id:el('profile-client').value.trim(), username:el('profile-username').value.trim()};
  }
  async function resumeAfterCooldown() {
    if (active || !pausedOperation) return;
    const pending = pausedOperation;
    if (pending.contractId !== el('contract-id').value.trim() || pending.contractId !== state?.contract?.id) {
      pausedOperation = null;
      renderCooldown();
      return;
    }
    if (cooldownUntil) {
      render((await send({op:'get_state'})).state);
      if (cooldownUntil || active || pausedOperation !== pending) return;
    }
    pausedOperation = null;
    run(pending.operation, pending.errorId);
  }

  async function run(operation, errorId) {
    if (active) return;
    if (cooldownUntil > performance.now() && busyLabels[operation.op] && operation.op !== 'save_payroll_pdf') {
      renderCooldown();
      el('catch-e-cooldown').scrollIntoView({block:'nearest'});
      return;
    }
    active = true; activeOperation = operation.op; operationStarted = performance.now(); showError(errorId, ''); render();
    let focus = null;
    try {
      const reply = await send(operation);
      if (reply.resumeAfterCooldown && reply.state.contract) {
        pausedOperation = {operation, errorId, contractId:reply.state.contract.id};
      }
      if (Object.hasOwn(operation, 'password')) operation.password = null;
      if (operation.op === 'review_setup' && reply.ok && reply.state.review?.sourceVersion === operation.sourceVersion) {
        acceptedReview = reply.state.review.id;
        focus = reply.state.review.billingCorrection ? 'review-billing-increase' : 'review-heading';
      }
      if (operation.op === 'apply_setup' && reply.ok && reply.state.review?.billingCorrection) {
        acceptedReview = reply.state.review.id;
        focus = 'review-billing-increase';
      }
      render(reply.state);
      if (operation.op === 'apply_setup' && reply.state.coreResult) el('core-result').scrollIntoView({block:'nearest'});
      if (reply.state.coreResult?.state === 'Waiting for Lease Overridden') focus = 'confirm-core-lease';
      if (operation.op === 'confirm_lease' && reply.ok && reply.state.contract?.paymentsEligible) focus = 'review-finance';
      if (operation.op === 'apply_payment' && reply.ok && reply.state.contract) renderArrangements(reply.state.contract.arrangements);
      if (operation.op === 'review_payment' && reply.ok) {
        const payment = reply.state.paymentReview;
        focus = payment?.ready ? 'payment-apply' : 'payment-review-panel';
      }
      if (operation.op === 'review_ecm' && reply.ok) {
        showError('ecm-notice', reply.notice);
        focus = 'ecm-title';
      }
      if (operation.op === 'preview_ecm_update' && reply.ok && reply.state.ecmUpdate) showEcmApproval(reply.state.ecmUpdate);
      if (operation.op === 'apply_ecm_update' && reply.ok) {
        showError('ecm-notice', reply.notice);
        focus = 'ecm-title';
      }
      if (operation.op === 'review_payment_variances' && reply.ok && reply.state.contract?.id === el('contract-id').value.trim())
        showPaymentVariances(reply.paymentVariances);
      if (operation.op === 'review_payroll' && reply.ok && reply.state.payrollReview) focus = 'payroll-title';
      if (operation.op === 'save_payroll_pdf' && reply.ok && reply.notice) showError('payroll-notice', reply.notice);
      if (['review_payment', 'apply_payment'].includes(operation.op) && reply.ok && reply.state.paymentReview?.result) {
        focus = ['review-fee', 'review-insurance'].find(id => !el(id).hidden) || 'payment-review-panel';
      }
      if (reply.error && !(cooldownUntil && reply.error.startsWith('Catch-e is limiting requests.'))) showError(errorId, reply.error);
      if (reply.field && Object.hasOwn(inputFields, reply.field)) focus = inputFields[reply.field][0];
    } catch (error) {
      showError(errorId, error.message || 'The desktop request could not be completed.');
    } finally {
      if (Object.hasOwn(operation, 'password')) operation.password = null;
      active = false; activeOperation = null; render();
      if (focus && (focus === 'confirm-core-lease' || !el('contract-view').hidden)) el(focus).focus();
    }
  }
  function validProfile() {
    for (const id of ['profile-environment','profile-client','profile-username']) if (!el(id).reportValidity()) return false;
    return true;
  }
  el('connection-form').addEventListener('submit', event => {
    event.preventDefault();
    if (!validProfile()) return;
    const password = el('profile-password').value; el('profile-password').value = '';
    if (!password) { showError('connection-error', 'Enter the API password, or use the saved login.'); return; }
    run({op:'sign_in', profile:profile(), password}, 'connection-error');
  });
  el('saved-login').addEventListener('click', () => {
    if (!validProfile()) return;
    el('profile-password').value = '';
    run({op:'sign_in_saved', profile:profile()}, 'connection-error');
  });
  el('connection-toggle').addEventListener('click', () => { formOpen = !formOpen; render(); });
  el('sign-out').addEventListener('click', async () => {
    await run({op:'sign_out'}, 'connection-error');
    formOpen = true; el('profile-password').value = ''; render();
  });
  el('theme-toggle').addEventListener('click', () => run({op:'set_theme', theme:state.theme === 'dark' ? 'light' : 'dark'}, 'load-error'));
  function loadContract() {
    if (!el('contract-id').reportValidity()) return;
    showError('load-error', '');
    showError('review-error', '');
    showError('payment-error', '');
    showError('ecm-error', '');
    acceptedReview = null;
    run({op:'load_contract', contractId:el('contract-id').value.trim()}, 'load-error');
  }
  el('load-form').addEventListener('submit', event => { event.preventDefault(); loadContract(); });
  el('reload-contract').addEventListener('click', loadContract);
  el('review-billing-increase').addEventListener('click', () => {
    if (state?.review?.billingCorrection && state.review.id === acceptedReview) el('core-apply').click();
    else el('review-form').requestSubmit();
  });
  el('core-apply').addEventListener('click', () => {
    const review = state?.review;
    if (!review?.coreReady || review.id !== acceptedReview || active) return;
    approvalReview = review.id;
    setText('core-approval-title', review.billingCorrection ? 'Confirm billing correction' : 'Apply core setup');
    setText('core-confirm', review.billingCorrection ? 'Apply billing correction' : 'Confirm and apply');
    setText('core-approval-description', 'Live · Contract ' + review.contractId);
    const changes = el('core-approval-changes');
    changes.replaceChildren();
    if (review.billingCorrection) {
      const check = review.billingCorrection;
      changes.appendChild(facts([
        ['Saved billings', String(check.savedCount)], ['Revised billings', String(check.count)],
        ['Saved final invoice', formatDate(check.savedFinal)], ['Revised final invoice', formatDate(check.final)],
        ['Contract End', formatDate(check.leaseEnd)]
      ]));
      const message = document.createElement('p');
      message.textContent = 'The extra invoice follows the client’s billing schedule. Post Ripper will verify the revised count, final invoice and budgets before the Lease step.';
      changes.appendChild(message);
      el('core-approval').showModal();
      return;
    }
    const rows = new Map(review.rows.map(item => [item.label, item]));
    function group(title, labels) {
      const section = document.createElement('section');
      cell(section, title, 'h3');
      section.appendChild(facts(labels.map(label => {
        const row = rows.get(label);
        return [label, display(row.proposed ?? row.value, row.kind)];
      }), 'core-approval-facts'));
      changes.appendChild(section);
    }
    if (!review.coreResuming) {
      group('Order', ['Contract status', 'Order status']);
      group('Billing', ['Contract start', 'First billing date', 'Billing interval', 'Payment method', 'Billing deferral']);
    }
    if (state.paymentsEnabled) {
      const lease = document.createElement('section');
      cell(lease, 'Lease · manual step', 'h3');
      cell(lease, 'Post Ripper pauses here. In Catch-e, open Lease → Vary, untick Overridden and Save.', 'p');
      changes.appendChild(lease);
    }
    group('Vehicle', ['Registration renewal', 'Start odometer date']);
    group('Finance', ['Finance reference', 'Finance start', 'Payment timing', 'First finance payment', 'Finance due day',
                      'Report finance payments']);
    el('core-approval').showModal();
  });
  el('core-cancel').addEventListener('click', () => el('core-approval').close());
  el('core-approval').addEventListener('close', () => { approvalReview = null; el('core-approval-changes').replaceChildren(); });
  el('core-confirm').addEventListener('click', () => {
    const reviewId = approvalReview;
    el('core-approval').close();
    if (!reviewId || state?.review?.id !== reviewId || !state.review.coreReady) return;
    acceptedReview = null;
    run({op:'apply_setup', reviewId}, 'load-error');
  });

  function reviewPayment(kind) {
    const record = state?.contract;
    if (!record || record.id !== el('contract-id').value.trim() || state.leaseConfirmed !== record.id) return;
    run({op:'review_payment', contractId:record.id, sourceVersion:record.sourceVersion, kind}, 'payment-error');
  }
  el('review-finance').addEventListener('click', () => reviewPayment('finance'));
  el('review-fee').addEventListener('click', () => reviewPayment('management-fee'));
  el('review-insurance').addEventListener('click', () => reviewPayment('comprehensive-insurance'));
  el('review-ecm').addEventListener('click', () => {
    const record = state?.contract;
    if (!record || record.id !== el('contract-id').value.trim()) return;
    run({op:'review_ecm', contractId:record.id, sourceVersion:record.sourceVersion}, 'ecm-error');
  });
  el('review-payment-variances').addEventListener('click', () => {
    const record = state?.contract;
    if (record) run({op:'review_payment_variances', contractId:record.id, sourceVersion:record.sourceVersion}, 'payment-variance-error');
  });
  el('choose-payroll').addEventListener('click', () => {
    const record = state?.contract;
    if (!record) return;
    showError('payroll-notice', '');
    run({op:'review_payroll', contractId:record.id, sourceVersion:record.sourceVersion}, 'payroll-error');
  });
  el('ecm-update-form').addEventListener('change', () => updateEcmSelection(renderedEcm, active || !!state?.busy));
  el('ecm-update-form').addEventListener('submit', event => {
    event.preventDefault();
    const record = state?.contract;
    if (!record || el('preview-ecm-update').disabled) return;
    showError('ecm-notice', '');
    run({op:'preview_ecm_update', contractId:record.id, sourceVersion:record.sourceVersion,
         period:Number(el('ecm-period').value), scope:el('ecm-scope').value,
         leaseConfirmed:el('ecm-lease-confirmed').checked, payrollConfirmed:el('ecm-payroll-confirmed').checked}, 'ecm-error');
  });
  el('ecm-cancel').addEventListener('click', () => el('ecm-approval').close());
  el('ecm-approval').addEventListener('close', () => { ecmApproval = null; });
  el('ecm-confirm').addEventListener('click', () => {
    const reviewId = ecmApproval;
    el('ecm-approval').close();
    if (reviewId && state?.ecmUpdate?.id === reviewId) run({op:'apply_ecm_update', reviewId}, 'ecm-error');
  });
  function confirmLease(errorId) {
    const record = state?.contract;
    if (record && record.id === el('contract-id').value.trim()) {
      run({op:'confirm_lease', contractId:record.id, sourceVersion:record.sourceVersion}, errorId);
    }
  }
  el('confirm-core-lease').addEventListener('click', () => confirmLease('load-error'));
  el('confirm-payment-lease').addEventListener('click', () => confirmLease('payment-error'));
  el('payment-apply').addEventListener('click', () => {
    const review = state?.paymentReview;
    if (!review?.ready || active || state.leaseConfirmed !== review.contractId) return;
    const proposal = review.proposal;
    paymentApproval = review.id;
    setText('payment-approval-title', 'Create ' + paymentLabels[review.type] + ' arrangement');
    setText('payment-approval-target', proposal.environment.toUpperCase() + ' · Contract ' + proposal.contractId +
            ' · Quote ' + proposal.quoteId);
    setText('payment-approval-account', 'Catch-e account ' + proposal.clientId + ' · ' + state.profile.username);
    const finance = review.type === 'finance';
    setText('payment-approval-payee', payeeLabels[review.type] + ' · ' + proposal.supplier);
    setText('payment-approval-frequency', 'Monthly · day ' + proposal.dueDay);
    setText('payment-approval-first', formatDate(proposal.firstDue));
    setText('payment-approval-final', formatDate(proposal.finalDue));
    setText('payment-approval-count', proposal.actual + ' payments · ' + proposal.deferred + ' deferred · ' + proposal.total + ' total periods');
    paymentAmounts(el('payment-approval-amounts'), proposal, finance);
    el('payment-approval').showModal();
  });
  el('payment-cancel').addEventListener('click', () => el('payment-approval').close());
  el('payment-approval').addEventListener('close', () => { paymentApproval = null; });
  el('payment-confirm').addEventListener('click', () => {
    const reviewId = paymentApproval;
    el('payment-approval').close();
    if (!reviewId || state?.paymentReview?.id !== reviewId || !state.paymentReview.ready ||
        state.leaseConfirmed !== state.paymentReview.contractId) return;
    run({op:'apply_payment', reviewId}, 'payment-error');
  });

  function invalidateReview() {
    if (!acceptedReview && !state?.paymentReview && !state?.ecmReview) return;
    acceptedReview = null;
    if (!state?.contract) return;
    send({op:'invalidate_review', sourceVersion:state.contract.sourceVersion}).then(reply => render(reply.state)).catch(() => {
      showError('review-error', 'The desktop connection was lost. Reload the contract before reviewing again.');
    });
  }
  el('contract-id').addEventListener('input', () => {
    showError('load-error', '');
    showError('review-error', '');
    showError('payment-error', '');
    showError('ecm-error', '');
    invalidateReview();
    render();
  });
  el('review-form').addEventListener('input', event => {
    showError('review-error', '');
    invalidateReview();
    for (const [key, [input, source, prefill, missing]] of Object.entries(inputFields)) {
      if (event.target.id === input) {
        const value = el(input).value;
        setText(source, value ? (value === state.contract.inputs[key] ? prefill : 'Edited for this review') : missing);
      }
    }
    render();
  });
  el('review-form').addEventListener('submit', event => {
    event.preventDefault();
    const record = state?.contract;
    if (!record || record.id !== el('contract-id').value.trim()) return;
    const inputs = Object.fromEntries(Object.entries(inputFields).map(([key, [input]]) => [key, el(input).value]));
    run({op:'review_setup', contractId:record.id, sourceVersion:record.sourceVersion, inputs}, 'review-error');
  });

  el('resume-catch-e').addEventListener('click', () => resumeAfterCooldown().catch(error => showError('catch-e-cooldown', error.message)));
  if (bridge) {
    send({op:'get_state'}).then(reply => render(reply.state)).catch(error => showError('connection-error', error.message));
    setInterval(() => {
      if (renderCooldown()) render();
      if (pausedOperation && !cooldownUntil) resumeAfterCooldown().catch(error => showError('catch-e-cooldown', error.message));
    }, 1000);
    let checkingProgress = false;
    setInterval(async () => {
      if (!active || !busyLabels[activeOperation] || checkingProgress) return;
      checkingProgress = true;
      try { render((await send({op:'get_state'})).state); }
      catch { /* The operation reports a bridge failure through its own request. */ }
      finally { checkingProgress = false; }
    }, 500);
    setInterval(() => {
      if (active) return;
      send({op:'get_state'}).then(reply => render(reply.state)).catch(() => showError('connection-error', 'The desktop connection was lost. Reopen Post Ripper.'));
    }, 10000);
  } else {
    setText('connection-state', 'Desktop app required');
    showError('connection-error', 'Open Post Ripper using its Windows launcher. This page cannot connect to Catch-e on its own.');
    document.querySelectorAll('button,input,select').forEach(node => { node.disabled = true; });
  }
})();
