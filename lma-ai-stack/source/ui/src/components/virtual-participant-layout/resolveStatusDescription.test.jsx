/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';

import {
  BADGE_COLORS,
  getVirtualParticipant,
  resolveStatusDescription,
  statusDetailMessage,
  StatusDetails,
  VP_STATUS_CONFIG,
} from './VirtualParticipantDetails';

// VirtualParticipantDetails.jsx calls generateClient() / ConsoleLogger at module
// load; stub aws-amplify so importing the module under test stays side-effect free.
vi.mock('../../api/client-shim', () => ({ generateClient: () => ({ graphql: vi.fn() }) }));
vi.mock('aws-amplify/utils', () => ({ ConsoleLogger: class {} }));

describe('resolveStatusDescription', () => {
  it('uses Fargate-specific copy for WAITING_FOR_CAPACITY on Fargate', () => {
    const text = resolveStatusDescription('WAITING_FOR_CAPACITY', 'FARGATE');
    expect(text).toMatch(/Fargate provisions serverless compute/i);
    expect(text).not.toMatch(/EC2|host slot|auto-scaler/i);
  });

  it('uses EC2-specific copy for WAITING_FOR_CAPACITY on EC2', () => {
    const text = resolveStatusDescription('WAITING_FOR_CAPACITY', 'EC2');
    expect(text).toMatch(/EC2 host slot/i);
    expect(text).toMatch(/auto-scaler/i);
  });

  it('uses launch-type-specific INITIALIZING copy', () => {
    expect(resolveStatusDescription('INITIALIZING', 'FARGATE')).toMatch(/Fargate task/i);
    expect(resolveStatusDescription('INITIALIZING', 'EC2')).toMatch(/EC2 host/i);
  });

  it('uses MicroVM-specific copy — the default launch type', () => {
    // MICROVM was initially missing from DESCRIPTION_BY_LAUNCH_TYPE, so the
    // DEFAULT launch type silently fell back to ECS-flavoured copy that told
    // users a container was being scheduled and to expect a ~60-90s capacity
    // wait. Neither is true for a MicroVM (snapshot resume, ~20-25s).
    const waiting = resolveStatusDescription('WAITING_FOR_CAPACITY', 'MICROVM');
    expect(waiting).toMatch(/MicroVM/i);
    expect(waiting).not.toMatch(/60|90|host slot|auto-scaler|Fargate/i);

    const init = resolveStatusDescription('INITIALIZING', 'MICROVM');
    expect(init).toMatch(/MicroVM/i);
    expect(init).not.toMatch(/EC2 host|Fargate task/i);
  });

  it('normalizes MicroVM launch type casing too', () => {
    expect(resolveStatusDescription('INITIALIZING', 'microvm')).toMatch(/MicroVM/i);
  });

  it('normalizes launch type casing', () => {
    expect(resolveStatusDescription('WAITING_FOR_CAPACITY', 'fargate')).toMatch(/Fargate/i);
    expect(resolveStatusDescription('WAITING_FOR_CAPACITY', 'ec2')).toMatch(/EC2/i);
  });

  it('falls back to neutral STATUS_CONFIG copy when launch type is unknown', () => {
    const neutral = VP_STATUS_CONFIG.WAITING_FOR_CAPACITY.description;
    expect(resolveStatusDescription('WAITING_FOR_CAPACITY', undefined)).toBe(neutral);
    expect(resolveStatusDescription('WAITING_FOR_CAPACITY', 'GARBAGE')).toBe(neutral);
    expect(neutral).not.toMatch(/EC2|Fargate/i);
  });

  it('falls back to neutral copy for statuses without launch-type variants', () => {
    expect(resolveStatusDescription('JOINING', 'FARGATE')).toBe(VP_STATUS_CONFIG.JOINING.description);
    expect(resolveStatusDescription('JOINING', 'EC2')).toBe(VP_STATUS_CONFIG.JOINING.description);
  });

  it('prefers an explicit backend statusMessage over any default', () => {
    const msg = 'Asked to leave by Jeremy Feldman.';
    expect(resolveStatusDescription('WAITING_FOR_CAPACITY', 'EC2', msg)).toBe(msg);
    expect(resolveStatusDescription('INITIALIZING', 'FARGATE', msg)).toBe(msg);
  });

  it('uses FAILED config description for an unknown status', () => {
    expect(resolveStatusDescription('NOPE', 'EC2')).toBe(VP_STATUS_CONFIG.FAILED.description);
  });
});

describe('STATUS_CONFIG', () => {
  // Whether this map covers every status a Virtual Participant can report is
  // asserted on the container side, in
  // `lma-virtual-participant-stack/backend/src/vp-status-updates.test.ts`,
  // which reads this file's keys and compares them with the `VP_STATUS` union
  // the container writes from. That test is set equality between the two, so it
  // fails whichever side adds a status without the other — which a second
  // hardcoded list over here would not. Vite will not read a file outside the
  // UI package, so the comparison lives there rather than in both places.
  it('gives every status a message, description, icon, type and colour', () => {
    // A status present in the map but missing one of these renders as a gap in
    // the status panel rather than as an obviously wrong value. How many
    // statuses there are is not asserted here: the container-side test owns
    // that, so adding one does not mean editing a count in two places.
    const statuses = Object.entries(VP_STATUS_CONFIG);
    expect(statuses.length).toBeGreaterThan(0);
    statuses.forEach(([status, config]) => {
      ['message', 'description', 'icon', 'type', 'color'].forEach((key) => {
        expect(config[key], `${status}.${key}`).toBeTruthy();
      });
    });
  });

  it('gives every status a colour a Cloudscape badge renders', () => {
    Object.entries(VP_STATUS_CONFIG).forEach(([status, config]) => {
      expect(BADGE_COLORS, `${status}.color`).toContain(config.color);
    });
  });
});

describe('the detail line under the status heading', () => {
  const prompting = {
    status: 'MANUAL_ACTION_REQUIRED',
    // A join step written after the prompt was raised.
    errorMessage: 'Loading the Google Meet join screen…',
    manualActionMessage: 'Solve the CAPTCHA in the live view.',
  };

  it("shows a pending prompt's own message, not the join step reported since", () => {
    expect(statusDetailMessage(prompting)).toBe('Solve the CAPTCHA in the live view.');
    render(
      <StatusDetails
        status={prompting.status}
        updatedAt="2026-11-30T10:00:00Z"
        statusMessage={statusDetailMessage(prompting)}
      />,
    );
    expect(screen.getByText('Manual action required')).toBeTruthy();
    expect(screen.getByText('Solve the CAPTCHA in the live view.')).toBeTruthy();
    expect(screen.queryByText(/Loading the Google Meet join screen/)).toBeNull();
  });

  it("falls back to the status's default when a prompt has no message", () => {
    const vp = { ...prompting, manualActionMessage: null };
    expect(statusDetailMessage(vp)).toBeNull();
    expect(resolveStatusDescription(vp.status, 'MICROVM', statusDetailMessage(vp))).toBe(
      VP_STATUS_CONFIG.MANUAL_ACTION_REQUIRED.description,
    );
  });

  it('shows the join step while joining, and no error text for a failed VP', () => {
    expect(statusDetailMessage({ status: 'JOINING', errorMessage: 'Loading the Google Meet join screen…' })).toBe(
      'Loading the Google Meet join screen…',
    );
    expect(statusDetailMessage({ status: 'FAILED', errorMessage: 'boom' })).toBeNull();
    expect(statusDetailMessage(null)).toBeNull();
  });
});

describe('the page read of a Virtual Participant', () => {
  it('selects the pending prompt, so a page opened while it waits shows it', () => {
    ['manualActionType', 'manualActionMessage', 'manualActionTimeoutSeconds', 'manualActionStartTime'].forEach(
      (field) => expect(getVirtualParticipant).toMatch(new RegExp(`\\b${field}\\b`)),
    );
  });
});
