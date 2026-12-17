# Ledgerly — Invoice Verification System

Ledgerly is a browser-based invoice workflow for accounts officers and managers. Upload an invoice photo or PDF, extract its text, verify the important fields, catch repeat invoice numbers, and automatically apply the manager's approval limit.

## Run locally

```sh
npm install
npm run dev
```

Open the local URL printed by Vite. The first OCR scan may need an internet connection to fetch Tesseract's English worker and language model. Invoice files are processed in the browser; records and original attachments are saved in that browser's local storage and IndexedDB.

## Workflow

- **Accounts officer:** Upload a photo or PDF (up to 15 MB), correct incomplete or inaccurate extracted fields, and save the record. Scanned PDFs are OCR'd; text-based PDFs are read directly. At most five PDF pages are scanned.
- **Automatic checks:** Required supplier, invoice number, date, and positive total are validated. A repeated supplier/invoice-number pair or low-confidence OCR is flagged. Complete, non-duplicate USD invoices within the auto-approval limit are approved; other complete invoices wait for a manager.
- **Manager:** Use the demo role switch at the lower left to view pending approvals, approve or reject invoices, and set the auto-approval limit. The limit applies to new uploads; changing it does not change previously processed invoices.
- **Reports:** View the invoice register and export it as CSV.

## Validation

```sh
npm test
npm run build
```

This is a local prototype, not a multi-user accounting system: the role switch is for demonstrating each workflow, not authentication or authorization, and approvals do not initiate payments. Data is isolated to the current browser profile. Use suitable authenticated storage, backups, access controls, and accounting-system integration before relying on it for payment decisions.