import { describe, expect, it } from 'vitest';
import { safeUrl } from '../api/safeUrl';
import { SseEvent, type GraphNode } from '../api/schemas';
import { shortIds } from '../context/packer';
import { COL_X, layoutAll } from '../graph/layout';
import { applyEvent, emptyCore } from '../state/reducer';

describe('bugfix regressions', () => {
  it('safeUrl rejects relative and protocol-relative URLs', () => {
    expect(safeUrl('/relative/path')).toBeNull();
    expect(safeUrl('//evil.example.com/x')).toBeNull();
    expect(safeUrl('javascript:alert(1)')).toBeNull();
    expect(safeUrl('https://quorum.example/path')).toBe('https://quorum.example/path');
    expect(safeUrl('http://localhost:8000')).toBe('http://localhost:8000');
  });

  it('layoutAll places alert nodes in column 3 without overlapping actions', () => {
    const nodes: GraphNode[] = [
      { id: 'f1', kind: 'fact', label: 'Fact', status: 'HEALTHY', stale: false, scope_teams: [] },
      { id: 'a1', kind: 'action', label: 'Act', status: 'QUARANTINED', stale: false, scope_teams: [] },
      { id: 'al1', kind: 'alert', label: 'Alert', status: 'HEALTHY', stale: false, scope_teams: [] },
    ];
    const edges = [
      { id: 'e1', source: 'f1', target: 'a1', type: 'LEADS_TO' as const },
      { id: 'e2', source: 'al1', target: 'a1', type: 'LEADS_TO' as const },
    ];
    const pos = layoutAll(nodes, edges);
    expect(pos['al1']?.x).toBe(COL_X[3]);
    expect(pos['al1']?.y).not.toBe(pos['a1']?.y);
  });

  it('SSE handles node_updated and correction_approved events', () => {
    const core = emptyCore();
    const actNode: GraphNode = {
      id: 'act1',
      kind: 'action',
      label: 'Email',
      status: 'QUARANTINED',
      stale: false,
      scope_teams: [],
      action: {
        type: 'email',
        reversibility: 'IRREVERSIBLE',
        executed: true,
        confirmed: true,
        gate: 'PASSED',
        correction_notice: {
          target_action_id: 'act1',
          recipient: 'u@example.com',
          original_subject: 'Subj',
          original_statement: 'Stmt',
          correction_subject: 'Corr',
          drafted_body: 'Body',
          verified_policy_citation: 'f1',
          status: 'READY_FOR_HUMAN_APPROVAL',
        },
      },
    };
    core.nodes = { act1: actNode };

    const ev1 = SseEvent.parse({
      seq: 1,
      ts: Date.now(),
      epoch: 2,
      type: 'correction_approved',
      data: { action_id: 'act1', status: 'APPROVED_PENDING_DELIVERY' },
    });
    const r1 = applyEvent(core, ev1);
    expect(r1.state.nodes?.act1?.action?.correction_notice?.status).toBe('APPROVED_PENDING_DELIVERY');

    const ev2 = SseEvent.parse({
      seq: 2,
      ts: Date.now(),
      epoch: 2,
      type: 'node_updated',
      data: { node: { ...actNode, label: 'Updated Email' } },
    });
    const r2 = applyEvent(r1.state, ev2);
    expect(r2.state.nodes?.act1?.label).toBe('Updated Email');
  });

  it('shortIds is deterministic regardless of input order', () => {
    const a: GraphNode = { id: 'f_a', kind: 'fact', label: 'A', status: 'HEALTHY', stale: false, valid_from: 100, scope_teams: [] };
    const b: GraphNode = { id: 'f_b', kind: 'fact', label: 'B', status: 'HEALTHY', stale: false, valid_from: 200, scope_teams: [] };
    const m1 = shortIds([a, b]);
    const m2 = shortIds([b, a]);
    expect(m1.get('f_a')).toBe('F1');
    expect(m2.get('f_a')).toBe('F1');
    expect(m1.get('f_b')).toBe('F2');
    expect(m2.get('f_b')).toBe('F2');
  });
});
