import * as pdfjs from 'pdfjs-dist';
import { createWorker } from 'tesseract.js';
import {
  createInvoice, extractInvoiceFields, formatCurrency, updateInvoice,
} from './core.js';
import './styles.css';

pdfjs.GlobalWorkerOptions.workerSrc = new URL('pdfjs-dist/build/pdf.worker.mjs', import.meta.url).toString();

const INVOICES_KEY = 'ledgerly.invoices';
const RULES_KEY = 'ledgerly.rules';
const ROLE_KEY = 'ledgerly.role';
const MAX_FILE_SIZE = 15 * 1024 * 1024;
const MAX_PDF_PAGES = 5;
const statusNames = {
  needs_review: 'Needs review',
  awaiting_approval: 'Awaiting approval',
  approved: 'Approved',
  rejected: 'Rejected',
};

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const escapeHTML = (value) => String(value ?? '').replace(/[&<>"']/g, (char) => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[char]));
const localRead = (key, fallback) => {
  try {
    const value = localStorage.getItem(key);
    return value ? JSON.parse(value) : fallback;
  } catch {
    return fallback;
  }
};

let invoices = localRead(INVOICES_KEY, []);
let rules = { autoApproveLimit: 500, ...localRead(RULES_KEY, {}) };
let role = localStorage.getItem(ROLE_KEY) || 'officer';
let activeFilter = 'all';
let pendingUpload = null;
let workerPromise;
let toastTimer;

function saveInvoices() {
  localStorage.setItem(INVOICES_KEY, JSON.stringify(invoices));
}

function saveRules() {
  localStorage.setItem(RULES_KEY, JSON.stringify(rules));
}

function openFileDatabase() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open('ledgerly-files', 1);
    request.onupgradeneeded = () => request.result.createObjectStore('attachments', { keyPath: 'id' });
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

async function saveAttachment(id, file) {
  const database = await openFileDatabase();
  return new Promise((resolve, reject) => {
    const transaction = database.transaction('attachments', 'readwrite');
    transaction.objectStore('attachments').put({ id, blob: file, name: file.name, type: file.type });
    transaction.oncomplete = () => resolve();
    transaction.onerror = () => reject(transaction.error);
  });
}

async function getAttachment(id) {
  const database = await openFileDatabase();
  return new Promise((resolve, reject) => {
    const request = database.transaction('attachments').objectStore('attachments').get(id);
    request.onsuccess = () => resolve(request.result ?? null);
    request.onerror = () => reject(request.error);
  });
}

function showToast(message) {
  const toast = $('#toast');
  toast.textContent = message;
  toast.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove('show'), 3200);
}

function sortedInvoices() {
  return [...invoices].sort((a, b) => b.createdAt.localeCompare(a.createdAt));
}

function initials(name) {
  return String(name || '?').trim().split(/\s+/).slice(0, 2).map((part) => part[0] || '').join('').toUpperCase();
}

function formatDate(value) {
  if (!value) return '—';
  const date = new Date(`${value}T00:00:00`);
  return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat(undefined, { dateStyle: 'medium' }).format(date);
}

function summarizeAmounts(records) {
  const currencies = [...new Set(records.map((invoice) => invoice.currency || 'USD'))];
  if (currencies.length > 1) return 'Multiple currencies';
  const total = records.reduce((sum, invoice) => sum + (Number(invoice.amount) || 0), 0);
  return formatCurrency(total, currencies[0] || 'USD');
}

function setRole(nextRole) {
  role = nextRole;
  localStorage.setItem(ROLE_KEY, role);
  const isManager = role === 'manager';
  $('#role-label').textContent = isManager ? 'Manager (demo)' : 'Accounts officer (demo)';
  $$('.manager-only').forEach((element) => element.classList.toggle('hidden', !isManager));
  if (!isManager && $('#view-rules').classList.contains('active')) setView('dashboard');
  if ($('#view-rules').classList.contains('active') && isManager) {
    $('#auto-approve-limit').value = rules.autoApproveLimit;
  }
  render();
}

function setView(view) {
  if (view === 'rules' && role !== 'manager') return;
  $$('.view').forEach((element) => element.classList.toggle('active', element.id === `view-${view}`));
  $$('.nav-link').forEach((element) => element.classList.toggle('active', element.dataset.view === view));
  $('#page-breadcrumb').textContent = { dashboard: 'Overview', invoices: 'Invoices', reports: 'Reports', rules: 'Approval rules' }[view] ?? 'Overview';
}

function statusMarkup(status) {
  return `<span class="status-pill status-${escapeHTML(status)}">${escapeHTML(statusNames[status] ?? status)}</span>`;
}

function renderDashboard() {
  const now = new Date();
  const approvedThisMonth = invoices.filter((invoice) => {
    const approvalDate = invoice.approvedAt || (invoice.status === 'approved' ? invoice.createdAt : null);
    if (!approvalDate) return false;
    const approvedAt = new Date(approvalDate);
    return invoice.status === 'approved' && approvedAt.getMonth() === now.getMonth() && approvedAt.getFullYear() === now.getFullYear();
  });
  $('#stat-processed').textContent = invoices.length;
  $('#stat-review').textContent = invoices.filter((invoice) => invoice.status === 'needs_review').length;
  $('#stat-awaiting').textContent = invoices.filter((invoice) => invoice.status === 'awaiting_approval').length;
  $('#stat-approved').textContent = approvedThisMonth.length;
  $('#stat-approved-amount').textContent = `${summarizeAmounts(approvedThisMonth)} total`;
  $('#review-count').textContent = invoices.filter((invoice) => invoice.status === 'needs_review').length;

  const recent = sortedInvoices().slice(0, 5);
  $('#recent-list').innerHTML = recent.length ? recent.map((invoice) => `
    <div class="invoice-row">
      <div class="vendor-mark">${escapeHTML(initials(invoice.vendor))}</div>
      <div class="vendor-copy"><b>${escapeHTML(invoice.vendor || 'Unknown supplier')}</b><small>${escapeHTML(invoice.invoiceNumber || 'No invoice number')} · ${escapeHTML(formatDate(invoice.invoiceDate))}</small></div>
      <div class="invoice-amount">${escapeHTML(formatCurrency(invoice.amount, invoice.currency))}</div>
    </div>`).join('') : '<div class="empty-mini">Your uploaded invoices will show up here.</div>';
  const attention = sortedInvoices().filter((invoice) => invoice.status === 'needs_review').slice(0, 4);
  $('#attention-list').innerHTML = attention.length ? attention.map((invoice) => `
    <div class="attention-item"><span class="attention-dot">●</span><div class="attention-copy"><b>${escapeHTML(invoice.vendor || invoice.fileName || 'Invoice needs review')}</b><small>${escapeHTML(invoice.issues?.[0] || 'Check invoice details')}</small></div><button data-open="${escapeHTML(invoice.id)}">Review</button></div>`).join('') : '<div class="empty-mini">Nothing needs your attention right now.</div>';
}

function renderInvoices() {
  const query = $('#invoice-search').value.trim().toLocaleLowerCase();
  const all = sortedInvoices();
  const filtered = all.filter((invoice) => (activeFilter === 'all' || invoice.status === activeFilter)
    && `${invoice.vendor} ${invoice.invoiceNumber} ${invoice.fileName}`.toLocaleLowerCase().includes(query));
  $('#filter-all-count').textContent = all.length;
  $('#filter-review-count').textContent = all.filter((invoice) => invoice.status === 'needs_review').length;
  $('#filter-awaiting-count').textContent = all.filter((invoice) => invoice.status === 'awaiting_approval').length;
  $('#filter-approved-count').textContent = all.filter((invoice) => invoice.status === 'approved').length;
  $('#invoice-table').innerHTML = filtered.map((invoice) => `
    <tr>
      <td>${escapeHTML(invoice.vendor || 'Unknown supplier')}</td>
      <td>${escapeHTML(invoice.invoiceNumber || '—')}</td>
      <td>${escapeHTML(formatDate(invoice.invoiceDate))}</td>
      <td>${escapeHTML(formatCurrency(invoice.amount, invoice.currency))}</td>
      <td>${statusMarkup(invoice.status)}</td>
      <td><button class="row-action" data-open="${escapeHTML(invoice.id)}">Open</button></td>
    </tr>`).join('');
  $('#empty-invoices').classList.toggle('visible', filtered.length === 0);
  $('table').style.display = filtered.length ? '' : 'none';
}

function renderReport() {
  const billable = invoices.filter((invoice) => invoice.status !== 'rejected');
  const approved = invoices.filter((invoice) => invoice.status === 'approved');
  const flagged = invoices.filter((invoice) => invoice.status === 'needs_review');
  $('#report-value').textContent = summarizeAmounts(billable);
  $('#report-approved').textContent = approved.length;
  $('#report-flagged').textContent = flagged.length;
  const rows = sortedInvoices();
  $('#report-list').innerHTML = `<div class="report-row report-head"><span>SUPPLIER</span><span>INVOICE</span><span>AMOUNT</span><span>STATUS</span></div>${rows.length ? rows.map((invoice) => `
    <div class="report-row"><span>${escapeHTML(invoice.vendor || 'Unknown supplier')}</span><span>${escapeHTML(invoice.invoiceNumber || '—')}</span><span>${escapeHTML(formatCurrency(invoice.amount, invoice.currency))}</span><span>${statusMarkup(invoice.status)}</span></div>`).join('') : '<div class="empty-mini">No invoice activity to report yet.</div>'}`;
}

function render() {
  renderDashboard();
  renderInvoices();
  renderReport();
}

function closeDialog() {
  $('#review-dialog').close();
  $('#dialog-content').innerHTML = '';
}

async function showDocument(id, file = null) {
  const attachment = file ? { blob: file, name: file.name, type: file.type } : await getAttachment(id).catch(() => null);
  const target = $('#document-preview');
  if (!target) return;
  if (!attachment) {
    target.innerHTML = '<div class="document-placeholder"><b>▧</b>Original document not available</div>';
    return;
  }
  try {
    let canvas;
    if (attachment.type.startsWith('image/')) {
      canvas = await imageCanvas(attachment.blob, 1800, 2400);
    } else if (attachment.type === 'application/pdf' || /\.pdf$/i.test(attachment.name)) {
      const pdf = await pdfjs.getDocument({ data: await attachment.blob.arrayBuffer() }).promise;
      const page = await pdf.getPage(1);
      const initialViewport = page.getViewport({ scale: 1 });
      const scale = Math.min(1.5, 1200 / initialViewport.width, 1800 / initialViewport.height);
      const viewport = page.getViewport({ scale });
      canvas = document.createElement('canvas');
      canvas.width = Math.ceil(viewport.width);
      canvas.height = Math.ceil(viewport.height);
      await page.render({ canvasContext: canvas.getContext('2d'), viewport }).promise;
      await pdf.destroy();
    } else {
      target.innerHTML = '<div class="document-placeholder"><b>▤</b>Document preview unavailable</div>';
      return;
    }
    target.replaceChildren(canvas);
  } catch {
    target.innerHTML = '<div class="document-placeholder"><b>▧</b>Document preview unavailable</div>';
  }
}

function fieldInput(name, label, value, type = 'text', options = {}) {
  if (name === 'currency') {
    return `<label>${label}<select name="${name}"><option value="">Unspecified</option>${['USD', 'EUR', 'GBP', 'CAD', 'AUD'].map((currency) => `<option value="${currency}" ${value === currency ? 'selected' : ''}>${currency}</option>`).join('')}</select></label>`;
  }
  const step = type === 'number' ? ' step="0.01" min="0.01"' : '';
  return `<label>${label}<input name="${name}" type="${type}" value="${escapeHTML(value ?? '')}"${step} ${options.required ? 'required' : ''}></label>`;
}

function openInvoiceDialog(invoice, options = {}) {
  const { file = null, extractedText = '', isNew = false } = options;
  const editable = invoice.status !== 'approved' && invoice.status !== 'rejected';
  const heading = isNew ? 'Check extracted details' : (invoice.vendor || 'Invoice details');
  $('#dialog-content').innerHTML = `
    <div class="dialog-content">
      <div class="dialog-heading"><div><p class="eyebrow">${isNew ? 'NEW INVOICE' : 'INVOICE RECORD'}</p><h2>${escapeHTML(heading)}</h2><p>${escapeHTML(invoice.fileName || invoice.invoiceNumber || 'Review invoice information')}</p></div>${statusMarkup(invoice.status)}</div>
      <form id="invoice-form" data-id="${escapeHTML(invoice.id)}">
        <div class="review-layout">
          <div class="review-fields">
            ${fieldInput('vendor', 'Supplier name', invoice.vendor, 'text', { required: true })}
            ${fieldInput('invoiceNumber', 'Invoice number', invoice.invoiceNumber, 'text', { required: true })}
            ${fieldInput('invoiceDate', 'Invoice date', invoice.invoiceDate, 'date', { required: true })}
            ${fieldInput('amount', 'Total amount', invoice.amount, 'number', { required: true })}
            ${fieldInput('currency', 'Currency', invoice.currency)}
          </div>
          <div id="document-preview" class="document-preview"><div class="document-placeholder"><b>◌</b>Loading document…</div></div>
        </div>
        ${invoice.issues?.length ? `<div class="issue-box"><b>Check these details</b><ul>${invoice.issues.map((issue) => `<li>${escapeHTML(issue)}</li>`).join('')}</ul></div>` : ''}
        <div class="dialog-actions">
          ${role === 'manager' && invoice.status === 'awaiting_approval' ? '<button class="button button-primary secondary-left" type="button" data-action="approve">Approve for payment</button>' : ''}
          ${role === 'manager' && invoice.status !== 'rejected' && invoice.status !== 'approved' ? '<button class="button button-secondary secondary-left" type="button" data-action="reject">Reject invoice</button>' : ''}
          ${editable ? '<button class="button button-primary" type="submit">Save and verify</button>' : '<button class="button button-secondary" type="button" data-action="close">Done</button>'}
        </div>
        ${extractedText ? `<p class="dialog-note">Text was extracted from the uploaded file and stored locally. Check fields against the original before saving.</p>` : ''}
      </form>
    </div>`;
  $('#review-dialog').showModal();
  showDocument(invoice.id, file);
  const form = $('#invoice-form');
  if (editable) form.addEventListener('submit', onInvoiceSave);
  $$('[data-action]', form).forEach((button) => button.addEventListener('click', () => onInvoiceAction(button.dataset.action, invoice.id)));
}

async function onInvoiceSave(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const current = invoices.find((invoice) => invoice.id === form.dataset.id);
  const fields = Object.fromEntries(new FormData(form));
  let updated;
  if (current) {
    updated = updateInvoice(current, fields, { invoices, autoApproveLimit: rules.autoApproveLimit });
    invoices = invoices.map((invoice) => invoice.id === current.id ? updated : invoice);
  } else {
    updated = updateInvoice(pendingUpload.invoice, fields, { invoices, autoApproveLimit: rules.autoApproveLimit });
    if (pendingUpload.file) await saveAttachment(updated.id, pendingUpload.file);
    invoices = [updated, ...invoices];
    pendingUpload = null;
  }
  saveInvoices();
  render();
  closeDialog();
  showToast(updated.status === 'approved' ? 'Invoice verified and approved automatically.' : updated.status === 'awaiting_approval' ? 'Verified invoice sent to the manager for approval.' : 'Invoice saved and flagged for a closer look.');
}

function onInvoiceAction(action, id) {
  if (action === 'close') {
    closeDialog();
    return;
  }
  const invoice = invoices.find((item) => item.id === id);
  if (!invoice || role !== 'manager') return;
  if (action === 'approve' && invoice.status === 'awaiting_approval') {
    invoice.status = 'approved';
    invoice.approvedAt = new Date().toISOString();
    invoice.issues = [];
    saveInvoices();
    render();
    closeDialog();
    showToast('Invoice approved for payment.');
  } else if (action === 'reject') {
    invoice.status = 'rejected';
    saveInvoices();
    render();
    closeDialog();
    showToast('Invoice rejected.');
  }
}

function showUploadProgress(filename) {
  $('#dialog-content').innerHTML = `
    <div class="dialog-content">
      <div class="dialog-heading"><div><p class="eyebrow">READING INVOICE</p><h2>Extracting invoice details</h2><p>${escapeHTML(filename)}</p></div></div>
      <div class="upload-progress"><div class="progress-track"><span id="progress-bar"></span></div><p id="progress-label">Preparing document…</p></div>
      <p class="dialog-note">Your document is processed in this browser. OCR may download its language model the first time you use it.</p>
    </div>`;
  $('#review-dialog').showModal();
}

function updateProgress(message, fraction = 0.1) {
  const label = $('#progress-label');
  if (!label) return;
  label.textContent = message;
  $('#progress-bar').style.width = `${Math.max(4, Math.min(100, Math.round(fraction * 100)))}%`;
}

async function getOCRWorker() {
  if (!workerPromise) {
    workerPromise = createWorker('eng', 1, {
      logger: (event) => {
        if (event.status === 'recognizing text') updateProgress('Reading invoice text…', 0.35 + event.progress * 0.55);
      },
    }).catch((error) => {
      workerPromise = null;
      throw error;
    });
  }
  return workerPromise;
}

async function imageCanvas(blob, maxWidth, maxHeight) {
  const bitmap = await createImageBitmap(blob);
  const scale = Math.min(1, maxWidth / bitmap.width, maxHeight / bitmap.height);
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.round(bitmap.width * scale));
  canvas.height = Math.max(1, Math.round(bitmap.height * scale));
  canvas.getContext('2d').drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  bitmap.close();
  return canvas;
}

async function readPDF(file) {
  const pdf = await pdfjs.getDocument({ data: await file.arrayBuffer() }).promise;
  const pageCount = Math.min(pdf.numPages, MAX_PDF_PAGES);
  let text = '';
  const pages = [];
  for (let pageNumber = 1; pageNumber <= pageCount; pageNumber += 1) {
    const page = await pdf.getPage(pageNumber);
    const content = await page.getTextContent();
    const pageText = content.items.map((item) => `${item.str}${item.hasEOL ? '\n' : ' '}`).join('');
    text += `${pageText}\n`;
    pages.push({ page, pageNumber, pageText });
  }
  if (pdf.numPages > MAX_PDF_PAGES) {
    showToast(`Only the first ${MAX_PDF_PAGES} PDF pages were scanned.`);
  }
  if (text.trim().length > 45) return { text, confidence: null };
  updateProgress('Scanning PDF pages…', 0.2);
  const worker = await getOCRWorker();
  let recognized = '';
  let confidenceTotal = 0;
  let confidenceCount = 0;
  for (const { page, pageNumber } of pages) {
    updateProgress(`Scanning PDF page ${pageNumber} of ${pageCount}…`, 0.25 + (pageNumber / pageCount) * 0.65);
    const initialViewport = page.getViewport({ scale: 1 });
    const scale = Math.min(1.7, 2400 / initialViewport.width, 3000 / initialViewport.height);
    const viewport = page.getViewport({ scale });
    const canvas = document.createElement('canvas');
    canvas.width = Math.ceil(viewport.width);
    canvas.height = Math.ceil(viewport.height);
    await page.render({ canvas, canvasContext: canvas.getContext('2d'), viewport }).promise;
    const result = await worker.recognize(canvas);
    recognized += `${result.data.text}\n`;
    if (Number.isFinite(result.data.confidence)) {
      confidenceTotal += result.data.confidence;
      confidenceCount += 1;
    }
    canvas.width = 0;
    canvas.height = 0;
  }
  return {
    text: `${text}\n${recognized}`,
    confidence: confidenceCount ? confidenceTotal / confidenceCount : null,
  };
}

async function readImage(file) {
  const worker = await getOCRWorker();
  updateProgress('Reading invoice text…', 0.35);
  const result = await worker.recognize(await imageCanvas(file, 2400, 3000));
  return { text: result.data.text, confidence: result.data.confidence };
}

async function handleUpload(file) {
  if (!file) return;
  const supported = file.type.startsWith('image/') || file.type === 'application/pdf' || /\.pdf$/i.test(file.name);
  if (!supported) {
    showToast('Please choose an image or PDF invoice.');
    return;
  }
  if (file.size > MAX_FILE_SIZE) {
    showToast('File is too large. Please upload a file under 15 MB.');
    return;
  }
  showUploadProgress(file.name);
  try {
    const { text, confidence } = file.type === 'application/pdf' || /\.pdf$/i.test(file.name)
      ? await readPDF(file)
      : await readImage(file);
    const invoice = createInvoice(extractInvoiceFields(text), {
      invoices, autoApproveLimit: rules.autoApproveLimit, fileName: file.name, fileType: file.type, confidence,
    });
    if (invoice.status !== 'needs_review') {
      await saveAttachment(invoice.id, file);
      invoices = [invoice, ...invoices];
      saveInvoices();
      render();
      closeDialog();
      showToast(invoice.status === 'approved'
        ? 'Invoice verified and approved automatically.'
        : 'Invoice verified and sent to the manager for approval.');
      return;
    }
    pendingUpload = { invoice, file };
    openInvoiceDialog(invoice, { file, extractedText: text, isNew: true });
  } catch (error) {
    $('#dialog-content').innerHTML = `<div class="dialog-content"><div class="dialog-heading"><div><p class="eyebrow">UPLOAD ISSUE</p><h2>We couldn’t process this file</h2><p>${escapeHTML(file.name)}</p></div></div><p class="dialog-note error-text">${escapeHTML(error.message || 'Check the file and try again.')}</p><div class="dialog-actions"><button class="button button-primary" type="button" data-action="close">Close</button></div></div>`;
    $('[data-action="close"]', $('#dialog-content')).addEventListener('click', closeDialog);
  }
}

function exportCSV() {
  const quote = (value) => {
    let safe = String(value ?? '');
    if (/^[\s]*[=+\-@]/.test(safe)) safe = `'${safe}`;
    return `"${safe.replace(/"/g, '""')}"`;
  };
  const rows = [
    ['Supplier', 'Invoice number', 'Invoice date', 'Amount', 'Currency', 'Status', 'Uploaded file'],
    ...sortedInvoices().map((invoice) => [
      invoice.vendor, invoice.invoiceNumber, invoice.invoiceDate, invoice.amount ?? '',
      invoice.currency, statusNames[invoice.status] ?? invoice.status, invoice.fileName,
    ]),
  ];
  const csv = rows.map((row) => row.map(quote).join(',')).join('\r\n');
  const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = `invoice-register-${new Date().toISOString().slice(0, 10)}.csv`;
  link.click();
  URL.revokeObjectURL(url);
}

$$('.nav-link').forEach((button) => button.addEventListener('click', () => setView(button.dataset.view)));
$$('[data-go]').forEach((button) => button.addEventListener('click', () => setView(button.dataset.go)));
$$('.upload-trigger').forEach((button) => button.addEventListener('click', () => $('#file-input').click()));
$('#file-input').addEventListener('change', (event) => {
  const [file] = event.target.files;
  event.target.value = '';
  handleUpload(file);
});
$('#role-toggle').addEventListener('click', () => setRole(role === 'manager' ? 'officer' : 'manager'));
$$('.filter-tab').forEach((button) => button.addEventListener('click', () => {
  activeFilter = button.dataset.filter;
  $$('.filter-tab').forEach((tab) => tab.classList.toggle('active', tab === button));
  renderInvoices();
}));
$('#invoice-search').addEventListener('input', renderInvoices);
$('#invoice-table').addEventListener('click', (event) => {
  const button = event.target.closest('[data-open]');
  if (button) {
    const invoice = invoices.find((item) => item.id === button.dataset.open);
    if (invoice) openInvoiceDialog(invoice);
  }
});
$('#attention-list').addEventListener('click', (event) => {
  const button = event.target.closest('[data-open]');
  if (button) {
    const invoice = invoices.find((item) => item.id === button.dataset.open);
    if (invoice) openInvoiceDialog(invoice);
  }
});
$('#review-dialog').addEventListener('click', (event) => {
  if (event.target === $('#review-dialog')) closeDialog();
});
$('#rules-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const limit = Number($('#auto-approve-limit').value);
  if (!Number.isFinite(limit) || limit < 0) return;
  rules.autoApproveLimit = limit;
  saveRules();
  $('#rules-saved').textContent = 'Saved';
  setTimeout(() => { $('#rules-saved').textContent = ''; }, 2500);
});
$('#export-report').addEventListener('click', exportCSV);
$('#today-label').textContent = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium' }).format(new Date());
$('#auto-approve-limit').value = rules.autoApproveLimit;
setRole(role);
