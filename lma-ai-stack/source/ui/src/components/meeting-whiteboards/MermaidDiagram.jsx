/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/* eslint-disable react/prop-types */
import React, { useEffect, useId, useRef, useState } from 'react';
import { Box } from '@cloudscape-design/components';
import { ConsoleLogger } from 'aws-amplify/utils';

import { quoteFlowchartLabels } from './mermaid-labels';
import { mermaidProblem } from './whiteboard-model';

const logger = new ConsoleLogger('MermaidDiagram');

let mermaidPromise = null;

/**
 * DOMPurify's SVG profile without the elements that load or link to another
 * address (image, feImage, a): a drawing in the subset has none, so whatever the
 * renderer adds of them is removed before the drawing is inserted.
 */
export const SANITIZE_OPTIONS = {
  USE_PROFILES: { svg: true, svgFilters: true },
  FORBID_TAGS: ['image', 'feImage', 'a'],
};

/**
 * The background of an edge label, the colour of the panel it is drawn on: white
 * in the light theme (and in the Whiteboards PDF), and Cloudscape's dark container
 * background in the dark theme.
 */
export const EDGE_LABEL_BACKGROUND = { light: '#ffffff', dark: '#161d26' };

/**
 * Mermaid draws an edge label's background at half opacity, so with labels as SVG
 * text the arrow shows through it and the label reads as struck through. Drawn
 * opaque, the arrow stops at the label. It is part of the drawing's own style
 * sheet, so the PDF's picture of the drawing has it too.
 */
export const EDGE_LABEL_CSS = '.edgeLabel rect { opacity: 1 !important; }';

/**
 * Mermaid and DOMPurify, loaded the first time a diagram is shown, so a page
 * without one never downloads them. Strict mode: labels are escaped and the
 * diagram is not interactive. Labels are SVG text rather than HTML, so the
 * sanitizing below keeps them. The server accepts only the subset
 * rules.check_mermaid allows, and the drawn SVG is sanitized again with
 * DOMPurify's SVG profile before it is inserted.
 */
export const loadMermaid = () => {
  if (!mermaidPromise) {
    mermaidPromise = Promise.all([import('mermaid'), import('dompurify')])
      .then(([{ default: mermaid }, { default: DOMPurify }]) => {
        // Labels are drawn as SVG text: by default flowcharts and mind maps put
        // them in HTML inside <foreignObject>, which DOMPurify's SVG profile
        // removes, and the diagram is then drawn with no labels at all.
        // A diagram that cannot be drawn throws, without the picture Mermaid
        // otherwise draws for it ("Syntax error in text"), which it leaves in an
        // element of its own at the foot of the page (`d<id>`). That element
        // is removed in any case, so a diagram that fails leaves nothing behind.
        mermaid.initialize({
          startOnLoad: false,
          securityLevel: 'strict',
          htmlLabels: false,
          flowchart: { htmlLabels: false },
          suppressErrorRendering: true,
          // Edge labels on an opaque background of the panel's colour (EDGE_LABEL_CSS).
          themeVariables: { edgeLabelBackground: EDGE_LABEL_BACKGROUND.light },
          themeCSS: EDGE_LABEL_CSS,
        });
        return {
          render: async (id, source) => {
            try {
              const { svg } = await mermaid.render(id, source);
              return DOMPurify.sanitize(svg, SANITIZE_OPTIONS);
            } finally {
              [`d${id}`, `i${id}`].forEach((leftover) => document.getElementById(leftover)?.remove());
            }
          },
        };
      })
      .catch((error) => {
        mermaidPromise = null;
        throw error;
      });
  }
  return mermaidPromise;
};

/**
 * A diagram drawn with `render(id, source)` (loadMermaid), each source passed
 * through `prepare` first. A flowchart that cannot be drawn as written is drawn
 * once more with its unquoted node and edge labels and bracketed subgraph
 * titles quoted (quoteFlowchartLabels), and only while the result is still in
 * the subset. When the repair changes nothing or leaves the subset, the first
 * attempt's error is thrown; when the second attempt fails, its error is. The
 * panel's own source is never changed.
 */
export const renderDiagram = async (render, id, source, prepare = (text) => text) => {
  try {
    return await render(id, prepare(source));
  } catch (error) {
    const repaired = quoteFlowchartLabels(source);
    if (repaired === source || mermaidProblem(repaired)) throw error;
    return render(id, prepare(repaired));
  }
};

const Source = ({ text, note }) => (
  <div>
    {note && (
      <Box variant="small" color="text-status-inactive">
        {note}
      </Box>
    )}
    <pre className="whiteboard-diagram-source">
      <code>{text}</code>
    </pre>
  </div>
);

/** The width, in pixels, a Gantt chart's 13px label takes per character (a generous average). */
const GANTT_CHAR_PX = 7.2;
const GANTT_KEYWORDS = new RegExp(
  `^(${[
    'title',
    'dateFormat',
    'axisFormat',
    'tickInterval',
    'excludes',
    'includes',
    'todayMarker',
    'weekday',
    'section',
    'displayMode',
    'inclusiveEndDates',
    'topAxis',
    'click',
    'accTitle',
    'accDescr',
  ].join('|')})\\b|^%%`,
);

/** The longest section name and the longest task label of a Gantt chart's source, in characters. */
export const ganttLabelLengths = (source) => {
  let section = 0;
  let task = 0;
  String(source || '')
    .split('\n')
    .slice(1)
    .map((line) => line.trim())
    .filter(Boolean)
    .forEach((line) => {
      if (/^section\s/.test(line)) section = Math.max(section, line.slice(8).trim().length);
      else if (!GANTT_KEYWORDS.test(line) && line.includes(':')) {
        task = Math.max(task, line.slice(0, line.indexOf(':')).trim().length);
      }
    });
  return { section, task };
};

/**
 * Where a Gantt chart's labels go. Mermaid writes a task's label in its bar when
 * it fits, else to the right of the bar while the label ends at least 1.5 times
 * the left padding before the chart's right edge, and otherwise to the left of
 * the bar, where it runs over the section names or off the chart. So the left
 * padding is as wide as the longest section name, and the right padding leaves
 * the longest label room to the right of a bar that ends at the last date; a
 * chart that is then wider than its panel scrolls sideways (MermaidDiagram)
 * rather than shrinking its 13px text.
 */
export const ganttLayout = (source, width) => {
  const { section, task } = ganttLabelLengths(source);
  const leftPadding = Math.round(Math.min(260, Math.max(120, section * GANTT_CHAR_PX + 24)));
  const rightPadding = Math.round(Math.max(75, task * GANTT_CHAR_PX + 1.5 * leftPadding + 12));
  const panel = Math.round(width || 0) || 960;
  // At least 360 pixels of timeline between the two.
  const useWidth = Math.max(480, panel, leftPadding + 360 + rightPadding);
  return { leftPadding, rightPadding, useWidth };
};

/**
 * The source as it is drawn, with LMA's own directive added after the source was
 * checked (which may hold none): Mermaid's dark theme on a dark page, and a Gantt
 * chart drawn at the width it has on the page rather than scaled down from the
 * page's width, with room for its labels (ganttLayout).
 */
export const sourceToDraw = (source, width, dark = false) => {
  const init = {};
  if (dark) {
    init.theme = 'dark';
    init.themeVariables = { edgeLabelBackground: EDGE_LABEL_BACKGROUND.dark };
  }
  if (/^\s*(%%[^\n]*\n\s*)*gantt\b/.test(source)) {
    const layout = ganttLayout(source, width);
    init.gantt = {
      useWidth: layout.useWidth,
      useMaxWidth: false,
      barHeight: 24,
      fontSize: 13,
      sectionFontSize: 13,
      // Room for the section names at the left, and for the labels at the
      // right; short dates on the axis, so they do not run together.
      leftPadding: layout.leftPadding,
      rightPadding: layout.rightPadding,
      axisFormat: '%d %b',
    };
  }
  return Object.keys(init).length ? `%%{init: ${JSON.stringify(init)}}%%\n${source}` : source;
};

/**
 * The least scale a diagram is drawn at: a wider one scrolls in its panel rather
 * than shrinking unreadably. Mermaid draws labels at 16px, so at least 13.6px.
 */
export const LEAST_DIAGRAM_SCALE = 0.85;

/**
 * The least width, in pixels, to draw a diagram's SVG at: LEAST_DIAGRAM_SCALE of
 * its own width (its viewBox), or 0 when that cannot be read.
 */
export const leastDrawnWidth = (svg, scale = LEAST_DIAGRAM_SCALE) => {
  const match = /viewBox="\s*[-\d.]+[\s,]+[-\d.]+[\s,]+([\d.]+)/.exec(String(svg || ''));
  const width = match ? Number(match[1]) : 0;
  return Number.isFinite(width) && width > 0 ? Math.round(width * scale) : 0;
};

const isDarkPage = () => typeof document !== 'undefined' && document.body.classList.contains('awsui-dark-mode');

/** Widths are followed in steps of this many pixels, so a resize redraws a chart only now and then. */
const WIDTH_STEP = 40;

/**
 * The width of the element `ref` holds, in WIDTH_STEP steps, or 0 while it is not
 * laid out (a tab that is not shown); and whether the page is dark. Each change
 * redraws a diagram that depends on it.
 */
const useDrawingContext = (ref, follow) => {
  const [width, setWidth] = useState(0);
  const [dark, setDark] = useState(isDarkPage);
  useEffect(() => {
    if (!follow || typeof ResizeObserver === 'undefined' || !ref.current) return undefined;
    const observer = new ResizeObserver(([entry]) => {
      const measured = Math.floor((entry?.contentRect?.width || 0) / WIDTH_STEP) * WIDTH_STEP;
      setWidth(measured);
    });
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, [ref, follow]);
  useEffect(() => {
    if (typeof MutationObserver === 'undefined' || typeof document === 'undefined') return undefined;
    const observer = new MutationObserver(() => setDark(isDarkPage()));
    observer.observe(document.body, { attributes: true, attributeFilter: ['class'] });
    return () => observer.disconnect();
  }, []);
  return { width, dark };
};

/**
 * Whether the drawn diagram in the element `ref` holds is wider than its panel,
 * and so scrolls sideways: measured once it is drawn (`drawing` changes) and
 * whenever the element's size changes.
 */
const useOverflowing = (ref, drawing) => {
  const [overflowing, setOverflowing] = useState(false);
  useEffect(() => {
    const element = ref.current;
    if (!element || !drawing) {
      setOverflowing(false);
      return undefined;
    }
    const measure = () => setOverflowing(element.scrollWidth > element.clientWidth + 1);
    measure();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [ref, drawing]);
  return overflowing;
};

/** Said under a diagram wider than its panel, which scrolls sideways. */
export const SCROLL_NOTE = 'This diagram is wider than the panel: scroll sideways to see all of it.';

/** A diagram panel's content, drawn; its source, when it cannot be drawn. */
const MermaidDiagram = ({ text }) => {
  const id = `wb-diagram-${useId().replace(/[^A-Za-z0-9_-]/g, '')}`;
  const [svg, setSvg] = useState(null);
  const [failed, setFailed] = useState(false);
  const boxRef = useRef(null);
  const diagramRef = useRef(null);
  const overflowing = useOverflowing(diagramRef, svg);
  const source = (text || '').trim();
  const problem = source ? mermaidProblem(source) : null;
  // Only a Gantt chart is drawn at a width of its own; others are drawn once and scaled.
  const isGantt = sourceToDraw(source, 1) !== source;
  const { width, dark } = useDrawingContext(boxRef, isGantt);

  useEffect(() => {
    let current = true;
    setSvg(null);
    setFailed(false);
    if (!source || problem) return undefined;
    // A Gantt chart on a tab that is not shown waits until it is laid out.
    if (isGantt && !width && typeof ResizeObserver !== 'undefined') return undefined;
    loadMermaid()
      .then((renderer) => renderDiagram(renderer.render, id, source, (drawn) => sourceToDraw(drawn, width, dark)))
      .then((sanitized) => {
        if (!current) return;
        if (sanitized) setSvg(sanitized);
        else setFailed(true);
      })
      .catch((error) => {
        logger.debug('diagram not drawn', error);
        if (current) setFailed(true);
      });
    return () => {
      current = false;
    };
  }, [id, source, problem, isGantt, width, dark]);

  let shown;
  if (!source) {
    shown = <Box color="text-status-inactive">No diagram yet.</Box>;
  } else if (problem || failed) {
    shown = <Source text={source} note={problem || 'This diagram could not be drawn; its source is shown.'} />;
  } else if (!svg) {
    shown = <Box color="text-status-inactive">Drawing the diagram…</Box>;
  } else {
    // Mermaid's own output in strict mode, sanitized with DOMPurify (loadMermaid).
    const markup = { __html: svg };
    // A Gantt chart is drawn at the width it needs, and scrolls at that width.
    const least = isGantt ? leastDrawnWidth(svg, 1) : leastDrawnWidth(svg);
    // A diagram wider than its panel scrolls sideways at a readable size rather
    // than shrinking (LEAST_DIAGRAM_SCALE). The scrollbar is always shown (the
    // CSS), a note says so, and the diagram can be scrolled from the keyboard.
    const scrolling = overflowing ? { tabIndex: 0, role: 'region', 'aria-label': 'Diagram, scrolls sideways' } : {};
    shown = (
      <div>
        <div
          ref={diagramRef}
          className={`whiteboard-diagram${overflowing ? ' whiteboard-diagram-scrolls' : ''}`}
          data-testid="whiteboard-diagram"
          style={least ? { '--whiteboard-diagram-least-width': `${least}px` } : undefined}
          // eslint-disable-next-line react/jsx-props-no-spreading
          {...scrolling}
          // eslint-disable-next-line react/no-danger
          dangerouslySetInnerHTML={markup}
        />
        {overflowing && (
          <Box variant="small" color="text-status-inactive">
            {SCROLL_NOTE}
          </Box>
        )}
      </div>
    );
  }
  // Measured whatever is shown, so a redrawn chart gets the panel's width.
  return <div ref={boxRef}>{shown}</div>;
};

export default MermaidDiagram;
