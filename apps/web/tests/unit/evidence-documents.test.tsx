import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { DocumentDetail, EvidenceRegister, RecordDetail } from '@/api';
import { EvidencePanel, EvidenceRegisterView, passageOf } from '@/features/case/EvidencePanel';
import evidence from '../parity/fixtures/evidence-CHG-1042-intake.json';
import { mockFetch, renderWithProviders } from './helpers';

afterEach(() => vi.unstubAllGlobals());

// Synthetic: the shipping confirmation the cardholder uploaded for CHG-1042.
const PID = 'PSG-DOC-2201-2-v1-p1-1';
const record: RecordDetail = {
  record_id: 'DOC-2201-2',
  kind: 'shipping_confirmation',
  status: 'pending_review',
  current_version: 1,
  versions: [{ version: 1, material_version: 1, status: 'current', fields: { file_name: 'shipping-confirmation.pdf', document_type: 'shipping_confirmation' }, content_hash: 'h', source: 'cardholder response', created_by: 'usr-priya-shah', created_at: '2026-11-10T17:08:00Z', attachments: [] }],
  findings: [],
} as unknown as RecordDetail;

const doc: DocumentDetail = {
  case_id: 'CHG-1042',
  record_id: 'DOC-2201-2',
  kind: 'shipping_confirmation',
  current_version: 1,
  versions: [
    {
      version: 1,
      current: true,
      attachment_id: 7,
      file_name: 'shipping-confirmation.pdf',
      content_type: 'application/pdf',
      document_type: 'shipping_confirmation',
      size_bytes: 1830,
      sha256: 'a'.repeat(64),
      uploaded_by: 'usr-priya-shah',
      uploaded_at: '2026-11-10T17:08:00Z',
      stored: true,
      original_url: '/api/cases/CHG-1042/documents/DOC-2201-2/original/7',
      extraction: { status: 'succeeded', method: 'pdf_text', parser_version: 'pdf-text+ocr-v1', page_count: 1, passage_count: 2, error: null, extraction_ms: 3 },
      passages: [
        { passage_id: 'PSG-DOC-2201-2-v1-p1-0', page: 1, passage_index: 0, text: 'Units shipped: 2', content_hash: 'c0', method: 'pdf_text', findings: [] },
        {
          passage_id: PID,
          page: 1,
          passage_index: 1,
          text: 'Delivered: Nov 8, 2026, signed by R. Alvarez at dock 3',
          content_hash: 'c1',
          method: 'pdf_text',
          findings: [
            { finding_id: 'FND-a', kind: 'note', status: 'open', statement: 'Two pumps were delivered.', stance: 'supports' },
            { finding_id: 'FND-b', kind: 'conflict', status: 'open', statement: 'The receipt charges for 2; PO-219 approved 1.', stance: 'contradicts' },
          ],
        },
      ],
    },
  ],
};

describe('Uploaded documents in the evidence inspector', () => {
  it('shows the file, processing, provenance, passages and the findings each passage supports or contradicts', async () => {
    mockFetch((c) => (c.url.includes('/documents/') ? doc : c.url.includes('/evidence/DOC-2201-2') ? record : new Response('{}', { status: 404 })));
    renderWithProviders(<EvidencePanel caseId="CHG-1042" sel={`DOC-2201-2#${PID}`} onSelect={() => {}} />);
    const section = await screen.findByTestId('document-section');
    expect(within(section).getByText(/shipping-confirmation\.pdf · Shipping confirmation/)).toBeTruthy();
    expect(within(section).getByTestId('extraction-status').textContent).toContain('Text extracted · PDF text layer · 1 page · 2 passages');
    expect(within(section).getByText(/parser pdf-text\+ocr-v1/)).toBeTruthy();
    const original = within(section).getByRole('link', { name: 'Open original' });
    expect(original.getAttribute('href')).toBe('/api/cases/CHG-1042/documents/DOC-2201-2/original/7');
    const passages = within(section).getAllByTestId('passage');
    expect(passages).toHaveLength(2);
    const cited = passages[1]!;
    expect(cited.id).toBe(`passage-${PID}`);
    expect(cited.className).toMatch(/passageFocus/); // the citation opened the record at this passage
    expect(within(cited).getByRole('link', { name: 'Page 1' }).getAttribute('href')).toBe('/api/cases/CHG-1042/documents/DOC-2201-2/original/7#page=1');
    expect(within(cited).getByText('Supports')).toBeTruthy();
    expect(within(cited).getByText('Contradicts')).toBeTruthy();
    expect(cited.querySelector('[data-stance="contradicts"]')?.textContent).toContain('PO-219 approved 1');
  });

  it('a passage citation on a finding names the page and opens the record at that passage', async () => {
    const ev: EvidenceRegister = {
      ...(evidence as EvidenceRegister),
      findings: [{ finding_id: 'FND-a', kind: 'note', statement: 'Two pumps were delivered.', status: 'open', resolved_by: null, links: [{ record_id: 'DOC-2201-2', version: 1, field: `passage:${PID}@82f1326305564986` }] }],
    };
    const onSelect = vi.fn();
    render(<EvidenceRegisterView ev={ev} onSelect={onSelect} />);
    await userEvent.setup().click(screen.getByRole('button', { name: 'DOC-2201-2 · v1 · page 1, passage 2' }));
    expect(onSelect).toHaveBeenCalledWith(`DOC-2201-2#${PID}`);
  });

  it('reads the passage id out of a citation field', () => {
    expect(passageOf(`passage:${PID}@abc`)).toBe(PID);
    expect(passageOf('approved_quantity')).toBeNull();
  });
});
