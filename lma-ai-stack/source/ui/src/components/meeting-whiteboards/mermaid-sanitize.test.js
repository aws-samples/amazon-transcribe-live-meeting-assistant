/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The sanitizing options a drawn diagram goes through, with the real DOMPurify:
 * the drawing keeps its shapes, text and markers and loses every element that
 * names another address.
 */
import { describe, expect, it } from 'vitest';
import DOMPurify from 'dompurify';

import { EDGE_LABEL_CSS, SANITIZE_OPTIONS } from './MermaidDiagram';

const sanitize = (svg) => DOMPurify.sanitize(svg, SANITIZE_OPTIONS);

describe('the sanitizing of a drawn diagram', () => {
  it('keeps shapes, text, markers and styles', () => {
    const svg =
      '<svg xmlns="http://www.w3.org/2000/svg"><style>.node rect{fill:#eee}</style>' +
      '<defs><marker id="arrow"><path d="M0,0 L10,5"/></marker></defs>' +
      '<g class="node"><rect width="10" height="10"/><text><tspan>Start</tspan></text></g>' +
      '<path d="M0,0 L5,5" marker-end="url(#arrow)"/></svg>';
    const out = sanitize(svg);
    expect(out).toContain('<rect');
    expect(out).toContain('Start');
    expect(out).toContain('<marker');
    expect(out).toContain('<style>');
  });

  it.each([
    '<svg><image href="https://example.com/a.png" width="10" height="10"/></svg>',
    '<svg><image xlink:href="https://example.com/a.png?q=1"/></svg>',
    '<svg><IMAGE href="https://example.com/a.png"/></svg>',
    '<svg><filter id="f"><feImage href="https://example.com/a.png"/></filter></svg>',
    '<svg><a href="https://example.com/"><text>x</text></a></svg>',
    '<svg><a xlink:href="https://example.com/"><text>x</text></a></svg>',
    '<svg><use href="https://example.com/sprite.svg#a"/></svg>',
  ])('removes the element that names an address in %j', (svg) => {
    const out = sanitize(svg);
    expect(out).not.toMatch(/example\.com/);
  });

  it('keeps the rule that draws edge labels on an opaque background', () => {
    // Mermaid puts themeCSS in the drawing's own style sheet, scoped to its id; the
    // PDF's picture is made from the same sanitized drawing.
    const svg =
      '<svg xmlns="http://www.w3.org/2000/svg" id="d1"><style>#d1 .edgeLabel rect{opacity:0.5;fill:#fff;}' +
      `#d1 ${EDGE_LABEL_CSS}</style><g class="edgeLabel"><rect class="background"/><text>calls</text></g></svg>`;
    const out = sanitize(svg);
    expect(out).toContain('.edgeLabel rect { opacity: 1 !important; }');
    expect(out).toContain('<rect class="background"');
  });
});
