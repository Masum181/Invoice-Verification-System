const FIELD_LABELS = {
  vendor: /(?:supplier|vendor|billed\s+by|invoice\s+from|from)\s*[:#-]\s*([^\n]+)/i,
  invoiceNumber: /(?:invoice\s*(?:number|no\.?|#)|inv\s*(?:no\.?|#))\s*[:#-]?\s*([A-Z0-9][A-Z0-9/-]*)/i,
  invoiceDate: /(?:invoice\s*)?date\s*[:#-]?\s*(\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4})/i,
  amount: /\b(?:grand\s+total|amount\s+due|total\s+due|invoice\s+total|total\s+amount|total)\s*[:#-]?\s*((?:USD|EUR|GBP|CAD|AUD)?\s*[$€£]?\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)/i,
};

function normalizeDate(value) {
  if (!value) return '';
  const iso = value.match(/^(\d{4})-(\d{1,2})-(\d{1,2})$/);
  if (iso) return `${iso[1]}-${iso[2].padStart(2, '0')}-${iso[3].padStart(2, '0')}`;
  const parts = value.split(/[/-]/);
  if (parts.length !== 3) return '';
  let [month, day, year] = parts;
  if (year.length === 2) year = Number(year) > 50 ? `19${year}` : `20${year}`;
  return `${year}-${month.padStart(2, '0')}-${day.padStart(2, '0')}`;
}

function normalizeVendor(value) {
  return value.trim().replace(/\s+/g, ' ').replace(/[,:;]+$/, '');
}

export function extractInvoiceFields(text) {
  const source = String(text ?? '').replace(/\r/g, '');
  const read = (field) => source.match(FIELD_LABELS[field])?.[1]?.trim() ?? '';
  const rawAmount = read('amount');
  const currencySymbol = rawAmount.match(/[$€£]/)?.[0];
  const currencyCode = rawAmount.match(/\b(USD|EUR|GBP|CAD|AUD)\b/i)?.[1]?.toUpperCase();
  const amount = rawAmount ? Number(rawAmount.replace(/[^0-9.]/g, '')) : null;
  const currency = currencySymbol === '€' ? 'EUR' : currencySymbol === '£' ? 'GBP' : currencySymbol === '$' ? 'USD' : currencyCode ?? '';

  return {
    vendor: normalizeVendor(read('vendor')),
    invoiceNumber: read('invoiceNumber').replace(/[.,;:]$/, ''),
    invoiceDate: normalizeDate(read('invoiceDate')),
    amount: Number.isFinite(amount) ? amount : null,
    currency,
  };
}

function normalizedKey(value) {
  return String(value ?? '').trim().toLocaleLowerCase().replace(/\s+/g, ' ');
}

export function findDuplicate(fields, invoices = [], excludeId = null) {
  const vendor = normalizedKey(fields.vendor);
  const invoiceNumber = normalizedKey(fields.invoiceNumber);
  if (!vendor || !invoiceNumber) return null;

  return invoices.find((invoice) => {
    if (invoice.id === excludeId || invoice.status === 'rejected') return false;
    return normalizedKey(invoice.vendor) === vendor
      && normalizedKey(invoice.invoiceNumber) === invoiceNumber;
  }) ?? null;
}

export function validateInvoice(fields, invoices = [], excludeId = null) {
  const issues = [];
  if (!fields.vendor?.trim()) issues.push('Supplier name is missing');
  if (!fields.invoiceNumber?.trim()) issues.push('Invoice number is missing');
  const parsedDate = fields.invoiceDate && Date.parse(`${fields.invoiceDate}T00:00:00Z`);
  if (!fields.invoiceDate || !/^\d{4}-\d{2}-\d{2}$/.test(fields.invoiceDate)
      || Number.isNaN(parsedDate) || new Date(parsedDate).toISOString().slice(0, 10) !== fields.invoiceDate) {
    issues.push('Invoice date is missing or invalid');
  }
  if (!Number.isFinite(Number(fields.amount)) || Number(fields.amount) <= 0) {
    issues.push('Total amount is missing or invalid');
  }

  const duplicate = findDuplicate(fields, invoices, excludeId);
  if (duplicate) issues.push(`Possible duplicate of ${duplicate.invoiceNumber}`);
  return { issues, duplicate };
}

export function createInvoice(fields, options = {}) {
  const {
    invoices = [], autoApproveLimit = 500, fileName = '', fileType = '', id = crypto.randomUUID(),
  } = options;
  const normalized = {
    vendor: String(fields.vendor ?? '').trim(),
    invoiceNumber: String(fields.invoiceNumber ?? '').trim(),
    invoiceDate: String(fields.invoiceDate ?? ''),
    amount: fields.amount === '' || fields.amount == null ? null : Number(fields.amount),
    currency: String(fields.currency ?? ''),
  };
  const { issues, duplicate } = validateInvoice(normalized, invoices);
  const status = issues.length
    ? 'needs_review'
    : normalized.amount <= autoApproveLimit ? 'approved' : 'awaiting_approval';

  return {
    id,
    ...normalized,
    fileName,
    fileType,
    createdAt: new Date().toISOString(),
    status,
    issues,
    duplicateOf: duplicate?.id ?? null,
  };
}

export function updateInvoice(invoice, fields, options = {}) {
  const { invoices = [], autoApproveLimit = 500 } = options;
  const normalized = {
    ...invoice,
    vendor: String(fields.vendor ?? '').trim(),
    invoiceNumber: String(fields.invoiceNumber ?? '').trim(),
    invoiceDate: String(fields.invoiceDate ?? ''),
    amount: fields.amount === '' || fields.amount == null ? null : Number(fields.amount),
    currency: String(fields.currency ?? ''),
  };
  const { issues, duplicate } = validateInvoice(normalized, invoices, invoice.id);
  const status = issues.length
    ? 'needs_review'
    : normalized.amount <= autoApproveLimit ? 'approved' : 'awaiting_approval';
  return { ...normalized, status, issues, duplicateOf: duplicate?.id ?? null };
}

export function formatCurrency(amount, currency = 'USD') {
  if (!Number.isFinite(Number(amount))) return '—';
  try {
    return new Intl.NumberFormat(undefined, { style: 'currency', currency: currency || 'USD' }).format(Number(amount));
  } catch {
    return `${currency || ''} ${Number(amount).toFixed(2)}`.trim();
  }
}
