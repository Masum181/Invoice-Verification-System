import test from 'node:test';
import assert from 'node:assert/strict';
import {
  createInvoice, extractInvoiceFields, findDuplicate, updateInvoice, validateInvoice,
} from '../src/core.js';

test('extracts labeled invoice fields from text', () => {
  assert.deepEqual(extractInvoiceFields(`Vendor: Acme Supplies
Invoice Number: AC-104
Invoice Date: 2026-04-15
Total Due: $1,245.50`), {
    vendor: 'Acme Supplies',
    invoiceNumber: 'AC-104',
    invoiceDate: '2026-04-15',
    amount: 1245.5,
    currency: 'USD',
  });
});

test('normalizes common dates and currency symbols', () => {
  const fields = extractInvoiceFields(`Supplier: Northwind
Invoice No: NW/22
Date: 4/5/26
Grand Total: €86.00`);
  assert.equal(fields.invoiceDate, '2026-04-05');
  assert.equal(fields.amount, 86);
  assert.equal(fields.currency, 'EUR');
});

test('reads currency codes and avoids treating subtotals as invoice totals', () => {
  const fields = extractInvoiceFields(`Vendor: Northwind
Invoice No: NW/23
Date: 2026-04-05
Subtotal: $60.00
Tax Total: $20.00
Grand Total: $100.00`);
  assert.equal(fields.amount, 100);
  assert.equal(fields.currency, 'USD');
});

test('uses a standalone total when no explicit invoice total is present', () => {
  const fields = extractInvoiceFields(`Vendor: Northwind
Invoice No: NW/23
Date: 2026-04-05
Subtotal: $60.00
Tax Total: $20.00
Total: CAD 79.50`);
  assert.equal(fields.amount, 79.5);
  assert.equal(fields.currency, 'CAD');
});

test('flags missing, invalid, and non-positive invoice data', () => {
  const result = validateInvoice({ vendor: '', invoiceNumber: '', invoiceDate: '2026-02-31', amount: 0 });
  assert.equal(result.issues.length, 4);
  assert.equal(result.duplicate, null);
});

test('creates an approved invoice only when all checks pass and it is within the rule', () => {
  const invoice = createInvoice({
    vendor: 'Acme Supplies', invoiceNumber: 'AC-104', invoiceDate: '2026-04-15', amount: 125, currency: 'USD',
  }, { id: 'one', autoApproveLimit: 200 });
  assert.equal(invoice.status, 'approved');
  assert.ok(invoice.approvedAt);
  assert.deepEqual(invoice.issues, []);
});

test('routes high-value invoices to approval and incomplete invoices to review', () => {
  const complete = createInvoice({
    vendor: 'Acme Supplies', invoiceNumber: 'AC-105', invoiceDate: '2026-04-15', amount: 250, currency: 'USD',
  }, { id: 'two', autoApproveLimit: 200 });
  const incomplete = createInvoice({ vendor: 'Acme Supplies' }, { id: 'three' });
  assert.equal(complete.status, 'awaiting_approval');
  assert.equal(complete.requiresApproval, true);
  assert.equal(incomplete.status, 'needs_review');
});

test('keeps an escalated invoice in manager approval after edits or rule changes', () => {
  const invoice = createInvoice({
    vendor: 'Acme Supplies', invoiceNumber: 'AC-106', invoiceDate: '2026-04-15', amount: 250, currency: 'USD',
  }, { id: 'four', autoApproveLimit: 200 });
  const edited = updateInvoice(invoice, { ...invoice, amount: 100 }, { invoices: [invoice], autoApproveLimit: 500 });
  assert.equal(edited.status, 'awaiting_approval');
  assert.equal(edited.requiresApproval, true);
});

test('requires manager approval for foreign-currency invoices', () => {
  const invoice = createInvoice({
    vendor: 'Acme Supplies', invoiceNumber: 'AC-108', invoiceDate: '2026-04-15', amount: 125, currency: 'EUR',
  }, { id: 'six', autoApproveLimit: 200 });
  assert.equal(invoice.status, 'awaiting_approval');
  assert.equal(invoice.requiresApproval, true);
});

test('flags low-confidence OCR for a human check before approval', () => {
  const invoice = createInvoice({
    vendor: 'Acme Supplies', invoiceNumber: 'AC-107', invoiceDate: '2026-04-15', amount: 125, currency: 'USD',
  }, { id: 'five', confidence: 42 });
  assert.equal(invoice.status, 'needs_review');
  assert.ok(invoice.issues.includes('OCR confidence is low'));
});

test('detects an existing supplier and invoice number regardless of capitalization', () => {
  const original = createInvoice({
    vendor: 'Acme Supplies', invoiceNumber: 'AC-104', invoiceDate: '2026-04-15', amount: 125,
  }, { id: 'one' });
  const duplicate = createInvoice({
    vendor: ' acme  supplies ', invoiceNumber: 'ac-104', invoiceDate: '2026-04-16', amount: 300,
  }, { id: 'two', invoices: [original] });
  assert.equal(findDuplicate(duplicate, [original]).id, 'one');
  assert.equal(duplicate.status, 'needs_review');
  assert.match(duplicate.issues[0], /Possible duplicate/);
});

test('does not flag rejected invoices as duplicate records', () => {
  const rejected = {
    id: 'old', vendor: 'Acme Supplies', invoiceNumber: 'AC-104', status: 'rejected',
  };
  assert.equal(findDuplicate({ vendor: 'Acme Supplies', invoiceNumber: 'AC-104' }, [rejected]), null);
});

test('rechecks details when an officer corrects a flagged record', () => {
  const duplicate = createInvoice({
    vendor: 'Acme Supplies', invoiceNumber: 'AC-104', invoiceDate: '2026-04-15', amount: 125,
  }, { id: 'two', invoices: [{ id: 'one', vendor: 'Acme Supplies', invoiceNumber: 'AC-104', status: 'approved' }] });
  const corrected = updateInvoice(duplicate, {
    vendor: 'Acme Supplies', invoiceNumber: 'AC-105', invoiceDate: '2026-04-15', amount: 125, currency: 'USD',
  }, { invoices: [duplicate], autoApproveLimit: 200 });
  assert.equal(corrected.status, 'approved');
  assert.deepEqual(corrected.issues, []);
});
