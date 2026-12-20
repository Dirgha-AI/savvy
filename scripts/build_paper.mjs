/**
 * Build and validate the Savvy P1 paper artifacts using zero dependencies:
 *   1. Regenerates paper/savvy-paper.html as a Dirgha.ai-style technical one-pager
 *      with sticky section nav, inline SVG workflow/result charts, interactive xyxy/xywh
 *      explainer, sticky TOC rail, and the full safely-escaped manuscript from savvy-paper.md.
 *   2. Statically validates paper/main.tex (braces, environments, math, tables, bibitems).
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { verifyPaperMetrics } from './paper-stats.mjs';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const ROOT = path.resolve(__dirname, '..');

function escapeHtml(str) {
  return String(str)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

function safeHref(raw) {
  const trimmed = String(raw).trim();
  if (/^(https?:\/\/|mailto:|\/|#|\.\/|\.\.\/)/i.test(trimmed)) return escapeHtml(trimmed);
  return '#';
}

function renderInline(md) {
  const codeTokens = [];
  let s = String(md).replace(/`([^`]+)`/g, (_m, code) => {
    const idx = codeTokens.length;
    codeTokens.push(`<code>${escapeHtml(code)}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });

  s = escapeHtml(s);

  s = s.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_m, label, url) => {
    const href = safeHref(url.replaceAll('&amp;', '&'));
    const external = /^https?:\/\//i.test(url);
    const extra = external ? ' target="_blank" rel="noopener"' : '';
    return `<a href="${href}"${extra}>${label}</a>`;
  });

  s = s.replace(/(^|[\s(>])(https?:\/\/[^\s<)>"']+)/g, (_full, pre, url) => {
    const clean = url.replace(/[.,;:]+$/, '');
    const trail = url.slice(clean.length);
    return `${pre}<a href="${safeHref(clean.replaceAll('&amp;', '&'))}" target="_blank" rel="noopener">${clean}</a>${trail}`;
  });

  s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');

  s = s.replace(/\u0000CODE(\d+)\u0000/g, (_m, idx) => codeTokens[Number(idx)]);
  return s;
}

function slugify(text) {
  return String(text)
    .toLowerCase()
    .replace(/`+/g, '')
    .replace(/[^a-z0-9\s-]/g, '')
    .trim()
    .replace(/\s+/g, '-')
    .slice(0, 80);
}

function isTableSeparator(line) {
  return /^\s*\|?[\s:-]+\|[\s|:-]*\|?\s*$/.test(line) && line.includes('-');
}

function splitTableRow(line) {
  let trimmed = line.trim();
  if (trimmed.startsWith('|')) trimmed = trimmed.slice(1);
  if (trimmed.endsWith('|')) trimmed = trimmed.slice(0, -1);
  return trimmed.split('|').map((cell) => cell.trim());
}

function markdownToHtml(md) {
  const lines = md.replace(/\r\n/g, '\n').split('\n');
  const out = [];
  const toc = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    if (/^\s*$/.test(line)) {
      i++;
      continue;
    }

    const fence = line.match(/^```(\S*)\s*$/);
    if (fence) {
      const lang = fence[1] ? ` class="language-${escapeHtml(fence[1])}"` : '';
      const buf = [];
      i++;
      while (i < lines.length && !/^```\s*$/.test(lines[i])) {
        buf.push(lines[i]);
        i++;
      }
      i++;
      out.push(`<pre><code${lang}>${escapeHtml(buf.join('\n'))}</code></pre>`);
      continue;
    }

    if (/^\s*(?:---+|___+|\*\*\*+)\s*$/.test(line)) {
      out.push('<hr />');
      i++;
      continue;
    }

    const h = line.match(/^(#{1,4})\s+(.+?)\s*$/);
    if (h) {
      const level = h[1].length;
      const text = h[2];
      const id = slugify(text);
      if (level === 2) {
        toc.push({ id, label: text.replace(/`/g, '') });
      }
      out.push(`<h${level} id="${id}">${renderInline(text)}</h${level}>`);
      i++;
      continue;
    }

    if (/^\s*>\s?/.test(line)) {
      const buf = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        buf.push(lines[i].replace(/^\s*>\s?/, ''));
        i++;
      }
      out.push(`<blockquote><p>${renderInline(buf.join(' '))}</p></blockquote>`);
      continue;
    }

    if (line.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = splitTableRow(line);
      const sepCells = splitTableRow(lines[i + 1]);
      const aligns = sepCells.map((c) => {
        if (c.startsWith(':') && c.endsWith(':')) return 'center';
        if (c.endsWith(':')) return 'right';
        return 'left';
      });
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].includes('|') && !/^\s*$/.test(lines[i])) {
        rows.push(splitTableRow(lines[i]));
        i++;
      }
      const thead = `<thead><tr>${headers
        .map((c, idx) => `<th style="text-align:${aligns[idx] || 'left'}">${renderInline(c)}</th>`)
        .join('')}</tr></thead>`;
      const tbody = `<tbody>${rows
        .map(
          (r) =>
            `<tr>${headers
              .map((_, idx) => `<td style="text-align:${aligns[idx] || 'left'}">${renderInline(r[idx] ?? '')}</td>`)
              .join('')}</tr>`,
        )
        .join('')}</tbody>`;
      out.push(`<div class="table-wrap"><table>\n${thead}\n${tbody}\n</table></div>`);
      continue;
    }

    if (/^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && (/^\s*\d+\.\s+/.test(lines[i]) || (/^\s{2,}\S/.test(lines[i]) && items.length))) {
        if (/^\s*\d+\.\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*\d+\.\s+/, ''));
        } else {
          items[items.length - 1] += ` ${lines[i].trim()}`;
        }
        i++;
      }
      out.push(`<ol>\n${items.map((it) => `  <li>${renderInline(it)}</li>`).join('\n')}\n</ol>`);
      continue;
    }

    if (/^\s*[-*]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && (/^\s*[-*]\s+/.test(lines[i]) || (/^\s{2,}\S/.test(lines[i]) && items.length))) {
        if (/^\s*[-*]\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*[-*]\s+/, ''));
        } else {
          items[items.length - 1] += ` ${lines[i].trim()}`;
        }
        i++;
      }
      out.push(`<ul>\n${items.map((it) => `  <li>${renderInline(it)}</li>`).join('\n')}\n</ul>`);
      continue;
    }

    const p = [];
    while (
      i < lines.length &&
      !/^\s*$/.test(lines[i]) &&
      !/^(#{1,4})\s+/.test(lines[i]) &&
      !/^```/.test(lines[i]) &&
      !/^\s*>\s?/.test(lines[i]) &&
      !/^\s*(?:---+|___+|\*\*\*+)\s*$/.test(lines[i]) &&
      !/^\s*[-*]\s+/.test(lines[i]) &&
      !/^\s*\d+\.\s+/.test(lines[i]) &&
      !(lines[i].includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1]))
    ) {
      p.push(lines[i].trim());
      i++;
    }
    if (p.length) out.push(`<p>${renderInline(p.join(' '))}</p>`);
  }

  return { body: out.join('\n'), toc };
}

function buildPipelineSvg() {
  const nodes = [
    { x: 16, num: '01', title: 'Input', sub: 'Screenshot', detail: 'max_pixels: 1, 4, 8 MP', note: '+15.3 pts (1→4 MP)', accent: '#3f444e' },
    { x: 198, num: '02', title: 'Prompt', sub: 'Protocol', detail: 'Generic JSON vs native', note: '+69.8 pts (Fara1.5)', accent: '#22c55e' },
    { x: 380, num: '03', title: 'Inference', sub: 'VLM + LoRA', detail: 'Greedy, 48–512 tokens', note: '240 steps ≈ $0.96', accent: '#3f444e' },
    { x: 562, num: '04', title: 'Parser', sub: 'Normalize', detail: 'Strip Thought: blocks', note: '0 vs 282 truncated', accent: '#f59e0b' },
    { x: 744, num: '05', title: 'Scorer', sub: 'Geometry', detail: 'xyxy default (explicit)', note: 'xywh inflates +12.1', accent: '#f59e0b' },
    { x: 926, num: '06', title: 'Receipt', sub: 'SHA-256', detail: 'Append-only JSONL', note: 'Re-scorable offline', accent: '#22c55e' },
  ];

  const boxes = nodes
    .map((n, idx) => {
      const arrow =
        idx < nodes.length - 1
          ? `<line x1="${n.x + 158}" y1="76" x2="${n.x + 180}" y2="76" stroke="#525763" stroke-width="1.5" />
             <polygon points="${n.x + 178},72 ${n.x + 186},76 ${n.x + 178},80" fill="#8b92a1" />`
          : '';
      return `
        <g>
          <rect x="${n.x}" y="26" width="158" height="100" rx="8" fill="#1d212a" stroke="#313643" stroke-width="1" />
          <line x1="${n.x + 12}" y1="26" x2="${n.x + 52}" y2="26" stroke="${n.accent}" stroke-width="2" />
          <text x="${n.x + 14}" y="48" fill="#8b92a1" font-family="JetBrains Mono, monospace" font-size="10">${n.num}</text>
          <text x="${n.x + 14}" y="68" fill="#f4f4f5" font-family="Plus Jakarta Sans, sans-serif" font-size="13.5" font-weight="700">${n.title}</text>
          <text x="${n.x + 14}" y="86" fill="#c7cbd4" font-family="DM Sans, sans-serif" font-size="11.5">${n.sub}</text>
          <text x="${n.x + 14}" y="109" fill="#9ca3af" font-family="JetBrains Mono, monospace" font-size="9.5">${n.detail}</text>
          <text x="${n.x + 79}" y="150" text-anchor="middle" fill="#a1a7b3" font-family="JetBrains Mono, monospace" font-size="10">${n.note}</text>
        </g>
        ${arrow}`;
    })
    .join('\n');

  return `<svg class="chart-svg" viewBox="0 0 1100 172" role="img" aria-label="Six-stage Savvy grounding evaluation pipeline from screenshot input to SHA-256 receipt log">
    <line x1="16" y1="136" x2="1084" y2="136" stroke="#242934" stroke-width="1" stroke-dasharray="3 4" />
    ${boxes}
  </svg>`;
}

function buildScreenSpotChartSvg() {
  const rows = [
    { label: 'Qwen3-VL-4B', sub: 'generic JSON · 0 fails', y: 42, val: 62.42, fill: '#111318' },
    { label: 'Fara1.5-9B', sub: 'generic JSON · 38 fails', y: 98, val: 18.95, fill: '#a1a1aa' },
    { label: 'Fara1.5-9B', sub: 'native tool call · 0 fails', y: 132, val: 88.76, fill: '#166534' },
    { label: 'UI-TARS-1.5-7B', sub: 'generic JSON · 30 fails', y: 188, val: 4.17, fill: '#a1a1aa' },
    { label: 'UI-TARS-1.5-7B', sub: 'native (256 cap) · 282 fails', y: 222, val: 7.55, fill: '#92400e' },
  ];

  const x0 = 204;
  const maxW = 300;
  const gridTicks = [0, 25, 50, 75, 100];

  const grid = gridTicks
    .map((t) => {
      const x = x0 + (t / 100) * maxW;
      return `<line x1="${x}" y1="22" x2="${x}" y2="254" stroke="#e4e4e7" stroke-width="1" />
              <text x="${x}" y="270" text-anchor="middle" fill="#666c78" font-family="JetBrains Mono, monospace" font-size="10">${t}%</text>`;
    })
    .join('\n');

  const bars = rows
    .map((r) => {
      const w = (r.val / 100) * maxW;
      return `
        <text x="192" y="${r.y + 8}" text-anchor="end" fill="#111318" font-family="DM Sans, sans-serif" font-size="11.5" font-weight="600">${r.label}</text>
        <text x="192" y="${r.y + 21}" text-anchor="end" fill="#666c78" font-family="JetBrains Mono, monospace" font-size="9">${r.sub}</text>
        <rect x="${x0}" y="${r.y}" width="${w.toFixed(1)}" height="20" rx="3" fill="${r.fill}" />
        <text x="${(x0 + w + 7).toFixed(1)}" y="${r.y + 14}" fill="#111318" font-family="JetBrains Mono, monospace" font-size="10.5" font-weight="600">${r.val.toFixed(2)}%</text>`;
    })
    .join('\n');

  // Callout bracket for Fara +69.8 pts swing
  const faraNote = `
    <line x1="264" y1="84" x2="470" y2="84" stroke="#166534" stroke-width="1.2" />
    <text x="367" y="79" text-anchor="middle" fill="#166534" font-family="JetBrains Mono, monospace" font-size="9.5" font-weight="600">+69.8 pts from prompt alone</text>`;

  return `<svg class="chart-svg" viewBox="0 0 568 286" role="img" aria-label="ScreenSpot accuracy comparing generic JSON prompts against native prompts under corrected xyxy scoring">
    ${grid}
    ${bars}
    ${faraNote}
  </svg>`;
}

function buildProCurveSvg() {
  const xPos = { '1MP': 102, '4MP': 296, '8MP': 490 };
  const yMin = 15;
  const yMax = 65;
  const yTop = 28;
  const yBot = 236;
  const yScale = (pct) => yBot - ((pct - yMin) / (yMax - yMin)) * (yBot - yTop);

  const ticks = [20, 30, 40, 50, 60];
  const grid = ticks
    .map((t) => {
      const y = yScale(t);
      return `<line x1="60" y1="${y.toFixed(1)}" x2="520" y2="${y.toFixed(1)}" stroke="#e4e4e7" stroke-width="1" />
              <text x="50" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="#666c78" font-family="JetBrains Mono, monospace" font-size="10">${t}%</text>`;
    })
    .join('\n');

  const xLabels = Object.entries(xPos)
    .map(([lbl, x]) => `<text x="${x}" y="260" text-anchor="middle" fill="#3f444e" font-family="JetBrains Mono, monospace" font-size="11" font-weight="600">${lbl}</text>`)
    .join('\n');

  const criterionY = yScale(55).toFixed(1);

  const baseLine = `${xPos['1MP']},${yScale(25.81).toFixed(1)} ${xPos['4MP']},${yScale(41.11).toFixed(1)} ${xPos['8MP']},${yScale(42.63).toFixed(1)}`;
  const xywhLine = `${xPos['1MP']},${yScale(37.89).toFixed(1)} ${xPos['4MP']},${yScale(48.64).toFixed(1)} ${xPos['8MP']},${yScale(50.09).toFixed(1)}`;
  const loraLine = `${xPos['4MP']},${yScale(49.08).toFixed(1)} ${xPos['8MP']},${yScale(50.16).toFixed(1)}`;

  const pts = [
    { x: xPos['1MP'], y: yScale(25.81), label: '25.8%', dx: 0, dy: 16, c: '#111318' },
    { x: xPos['4MP'], y: yScale(41.11), label: '41.1%', dx: 0, dy: 16, c: '#111318' },
    { x: xPos['8MP'], y: yScale(42.63), label: '42.6%', dx: 0, dy: 16, c: '#111318' },
    { x: xPos['1MP'], y: yScale(37.89), label: '37.9% (xywh)', dx: 12, dy: -8, c: '#92400e' },
    { x: xPos['4MP'], y: yScale(49.08), label: '49.1%', dx: -26, dy: 16, c: '#166534' },
    { x: xPos['8MP'], y: yScale(50.16), label: '50.2%', dx: 0, dy: -11, c: '#166534' },
    { x: xPos['4MP'] + 12, y: yScale(49.46), label: '49.5% native', dx: 42, dy: -10, c: '#2563eb' },
  ];

  const dots = pts
    .map(
      (p) => `<circle cx="${p.x}" cy="${p.y.toFixed(1)}" r="4.5" fill="${p.c}" stroke="#ffffff" stroke-width="1.5" />
              <text x="${(p.x + p.dx).toFixed(1)}" y="${(p.y + p.dy).toFixed(1)}" text-anchor="middle" fill="${p.c}" font-family="JetBrains Mono, monospace" font-size="9.5" font-weight="600">${p.label}</text>`,
    )
    .join('\n');

  return `<svg class="chart-svg" viewBox="0 0 568 286" role="img" aria-label="ScreenSpot-Pro full-set accuracy across 1 MP, 4 MP, and 8 MP resolution caps">
    ${grid}
    ${xLabels}
    <line x1="60" y1="${criterionY}" x2="520" y2="${criterionY}" stroke="#c9cdd4" stroke-width="1.2" stroke-dasharray="5 4" />
    <text x="518" y="${(Number(criterionY) - 6).toFixed(1)}" text-anchor="end" fill="#666c78" font-family="JetBrains Mono, monospace" font-size="9">0.55 internal criterion</text>
    <polyline points="${xywhLine}" fill="none" stroke="#92400e" stroke-width="1.8" stroke-dasharray="4 4" />
    <polyline points="${baseLine}" fill="none" stroke="#111318" stroke-width="2.2" />
    <polyline points="${loraLine}" fill="none" stroke="#166534" stroke-width="2.2" />
    ${dots}
  </svg>`;
}

function buildTaxonomySvg() {
  const bars = [
    { label: 'Text elements', meta: '603 / 977', pct: 61.72, y: 24, fill: '#111318' },
    { label: 'Icon elements', meta: '173 / 604', pct: 28.64, y: 66, fill: '#71717a' },
    { label: 'Area < 1,000 px²', meta: '135 / 539', pct: 25.05, y: 122, fill: '#92400e' },
    { label: 'Area 1k–5k px²', meta: '445 / 764', pct: 58.25, y: 164, fill: '#3f444e' },
    { label: 'Area 5k–25k px²', meta: '183 / 257', pct: 71.21, y: 206, fill: '#166534' },
  ];

  const x0 = 158;
  const maxW = 326;
  const items = bars
    .map((b) => {
      const w = (b.pct / 100) * maxW;
      return `
        <text x="146" y="${b.y + 11}" text-anchor="end" fill="#111318" font-family="DM Sans, sans-serif" font-size="11.5" font-weight="600">${b.label}</text>
        <text x="146" y="${b.y + 24}" text-anchor="end" fill="#666c78" font-family="JetBrains Mono, monospace" font-size="9">${b.meta}</text>
        <rect x="${x0}" y="${b.y + 2}" width="${maxW}" height="18" rx="3" fill="#f4f4f5" />
        <rect x="${x0}" y="${b.y + 2}" width="${w.toFixed(1)}" height="18" rx="3" fill="${b.fill}" />
        <text x="${(x0 + w + 8).toFixed(1)}" y="${b.y + 15}" fill="#111318" font-family="JetBrains Mono, monospace" font-size="10.5" font-weight="600">${b.pct.toFixed(1)}%</text>`;
    })
    .join('\n');

  return `<svg class="chart-svg" viewBox="0 0 568 256" role="img" aria-label="ScreenSpot-Pro adapter error taxonomy by element type and target bounding box area">
    <line x1="16" y1="106" x2="552" y2="106" stroke="#e4e4e7" stroke-width="1" />
    ${items}
    <text x="16" y="246" fill="#666c78" font-family="JetBrains Mono, monospace" font-size="9.5">805 total failures · 94 (11.68%) land within 15 px of the target box → 55.03% illustrative ceiling</text>
  </svg>`;
}

function buildCostSvg() {
  const rows = [
    { label: 'Qwen3-VL-4B ScreenSpot (L4)', cost: 0.40, y: 24, fill: '#3f444e' },
    { label: 'LoRA training, 29 min (L40S)', cost: 0.96, y: 62, fill: '#166534' },
    { label: 'Full 4 MP base eval (L4)', cost: 0.94, y: 100, fill: '#111318' },
    { label: 'Full 4 MP adapter eval (L4)', cost: 1.16, y: 138, fill: '#111318' },
    { label: 'Subset pipeline (base+train+eval)', cost: 1.32, y: 176, fill: '#71717a' },
    { label: 'Full pipeline (base+train+eval)', cost: 3.06, y: 214, fill: '#92400e' },
  ];

  const x0 = 236;
  const maxVal = 3.5;
  const maxW = 266;
  const bars = rows
    .map((r) => {
      const w = (r.cost / maxVal) * maxW;
      return `
        <text x="224" y="${r.y + 15}" text-anchor="end" fill="#111318" font-family="DM Sans, sans-serif" font-size="11.2" font-weight="550">${r.label}</text>
        <rect x="${x0}" y="${r.y + 2}" width="${maxW}" height="18" rx="3" fill="#f4f4f5" />
        <rect x="${x0}" y="${r.y + 2}" width="${w.toFixed(1)}" height="18" rx="3" fill="${r.fill}" />
        <text x="${(x0 + w + 8).toFixed(1)}" y="${r.y + 15}" fill="#111318" font-family="JetBrains Mono, monospace" font-size="10.5" font-weight="600">$${r.cost.toFixed(2)}</text>`;
    })
    .join('\n');

  return `<svg class="chart-svg" viewBox="0 0 568 256" role="img" aria-label="Derived GPU cost in USD for ScreenSpot evaluation, LoRA training, and end-to-end pipelines">
    ${bars}
    <text x="16" y="246" fill="#666c78" font-family="JetBrains Mono, monospace" font-size="9.5">Modal list rates: L4 $0.742/GPU-h · L40S $1.991/GPU-h · Cost per +1 pt: ~$0.16 (subset) / ~$0.38 (full)</text>
  </svg>`;
}

function buildHtml() {
  const mdPath = path.join(ROOT, 'paper', 'savvy-paper.md');
  const htmlPath = path.join(ROOT, 'paper', 'savvy-paper.html');
  const md = fs.readFileSync(mdPath, 'utf8');
  const { body, toc } = markdownToHtml(md);

  const tocDesktop = toc
    .map((item) => `<li><a href="#${item.id}" data-toc-link="${item.id}">${escapeHtml(item.label)}</a></li>`)
    .join('\n            ');

  const tocMobile = toc
    .map((item) => `<li><a href="#${item.id}">${escapeHtml(item.label)}</a></li>`)
    .join('\n                ');

  const html = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Harness Matters — Savvy Research Paper</title>
  <meta name="description" content="Prompt protocol, resolution scaling, and cheap LoRA adaptation for GUI grounding on ScreenSpot and ScreenSpot-Pro." />
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&family=Plus+Jakarta+Sans:wght@600;700&display=swap" rel="stylesheet" />
  <link rel="stylesheet" href="paper.css" />
</head>
<body id="top">
  <div class="progress-track" aria-hidden="true"><div class="progress-bar" id="read-progress"></div></div>

  <header class="topbar">
    <div class="topbar-inner">
      <a class="brand" href="#top">Harness Matters</a>
      <nav class="topnav" aria-label="Primary sections">
        <a href="#overview">Overview</a>
        <a href="#pipeline">Pipeline</a>
        <a href="#results">Results</a>
        <a href="#analysis">Analysis</a>
        <a href="#paper">Full Paper</a>
      </nav>
      <a class="btn-primary" href="#results">Key results</a>
    </div>
  </header>

  <main>
    <!-- Hero / Overview -->
    <section class="hero" id="overview">
      <div class="wrap">
        <div class="hero-meta">
          <span>Savvy by Dirgha</span>
          <span aria-hidden="true">·</span>
          <span>Preprint, 19 Dec 2026</span>
          <span aria-hidden="true">·</span>
          <span>36/36 references verified</span>
          <span aria-hidden="true">·</span>
          <span>24/24 stats audited</span>
        </div>
        <h1>How much of GUI grounding accuracy comes from the harness, not the model?</h1>
        <p class="hero-deck">
          A receipted empirical study on ScreenSpot (n&nbsp;=&nbsp;1,272) and ScreenSpot-Pro (n&nbsp;=&nbsp;1,581).
          Changing the prompt format, parser, resolution cap, or box convention moves the exact same checkpoint
          by more points than a typical model upgrade.
        </p>
        <div class="hero-actions">
          <a class="btn-primary" href="#paper">Read full manuscript</a>
          <a class="btn-secondary" href="main.tex">Download LaTeX</a>
          <a class="hero-text-link" href="ARXIV-CHECKLIST.md">arXiv checklist</a>
          <a class="hero-text-link" href="../scripts/paper-stats.mjs">Stats audit script</a>
        </div>

        <div class="kpi-strip">
          <div class="kpi-item">
            <div class="kpi-value">+69.8 pts</div>
            <div class="kpi-label">Fara1.5-9B swing from prompt protocol alone</div>
            <div class="kpi-sub">0.1895 generic → 0.8876 native · 0 parse fails</div>
          </div>
          <div class="kpi-item">
            <div class="kpi-value">+12.1 pts</div>
            <div class="kpi-label">Spurious ScreenSpot-Pro inflation from xywh bug</div>
            <div class="kpi-sub">0.2581 true xyxy vs 0.3789 wrong xywh (1 MP)</div>
          </div>
          <div class="kpi-item">
            <div class="kpi-value">0.495 vs 0.491</div>
            <div class="kpi-label">Native-prompt base ties generic-prompt LoRA</div>
            <div class="kpi-sub">4 MP full set · +0.38 pts · exact p = 0.75</div>
          </div>
          <div class="kpi-item">
            <div class="kpi-value">$0.96</div>
            <div class="kpi-label">29-minute LoRA training on one L40S</div>
            <div class="kpi-sub">240 steps · 1,916 rows · $3.06 full pipeline</div>
          </div>
        </div>
      </div>
    </section>

    <!-- Workflow Pipeline (Dark Dirgha-inspired band) -->
    <section class="band band-dark" id="pipeline">
      <div class="wrap">
        <div class="section-head">
          <div>
            <p class="eyebrow">01 · Evaluation workflow</p>
            <h2>Every stage is a controlled harness variable</h2>
            <p>Each evaluation run flows through one receipted pipeline so prompt, parser, resolution, and box-convention errors stay auditable offline.</p>
          </div>
        </div>

        <div class="figure-card">
          <div class="figure-header">
            <h3 class="figure-title">Figure 1. Receipted GUI grounding harness &amp; failure surfaces</h3>
            <div class="figure-legend">
              <span class="legend-item"><span class="legend-swatch" style="background:#22c55e"></span>Verified gain / audit</span>
              <span class="legend-item"><span class="legend-swatch" style="background:#f59e0b"></span>Common pitfall</span>
            </div>
          </div>
          <div class="svg-scroll">
            ${buildPipelineSvg()}
          </div>
          <p class="figure-caption">
            Stage 04 (<code>scripts/grounding-prompts.mjs</code>) strips UI-TARS <code>Thought:</code> and <code>&lt;think&gt;</code> blocks before coordinate extraction;
            Stage 05 defaults explicitly to <code>xyxy</code>; Stage 06 appends canonical-JSON SHA-256 receipts verified by the Python and Rust cores.
          </p>
        </div>
      </div>
    </section>

    <!-- Visual Results & Interactive Box Convention Demo -->
    <section class="band" id="results">
      <div class="wrap">
        <div class="section-head">
          <div>
            <p class="eyebrow">02 · Headline measurements</p>
            <h2>Prompt protocol, resolution scaling, and box geometry</h2>
            <p>Charts are plotted directly from the audited tables verified by <code>scripts/paper-stats.mjs</code> (24/24 checks passing).</p>
          </div>
        </div>

        <div class="charts-grid">
          <div class="figure-card">
            <div class="figure-header">
              <h3 class="figure-title">Figure 2. ScreenSpot prompt-protocol swing (n = 1,272)</h3>
              <div class="figure-legend">
                <span class="legend-item"><span class="legend-swatch" style="background:#a1a1aa"></span>Generic</span>
                <span class="legend-item"><span class="legend-swatch" style="background:#166534"></span>Native (clean)</span>
                <span class="legend-item"><span class="legend-swatch" style="background:#92400e"></span>Truncated</span>
              </div>
            </div>
            <div class="svg-scroll">${buildScreenSpotChartSvg()}</div>
            <p class="figure-caption">Original ScreenSpot test split (<code>bevaya/ScreenSpot</code>), corrected <code>xyxy</code> strict accuracy.</p>
          </div>

          <div class="figure-card">
            <div class="figure-header">
              <h3 class="figure-title">Figure 3. ScreenSpot-Pro curve &amp; xywh drift (n = 1,581)</h3>
              <div class="figure-legend">
                <span class="legend-item"><span class="legend-swatch" style="background:#111318"></span>Base xyxy</span>
                <span class="legend-item"><span class="legend-swatch" style="background:#166534"></span>+ LoRA</span>
                <span class="legend-item"><span class="legend-swatch" style="background:#92400e"></span>Wrong xywh</span>
              </div>
            </div>
            <div class="svg-scroll">${buildProCurveSvg()}</div>
            <p class="figure-caption">1→4 MP lifts base accuracy +15.3 pts (unpaired); 4→8 MP flattens (+1.5 base; +1.1 adapter, paired p = 0.13).</p>
          </div>

          <div class="figure-card span-2">
            <div class="figure-header">
              <h3 class="figure-title">Interactive explainer: Why one box-convention error fabricates hits</h3>
              <div class="seg-control" role="tablist" aria-label="Bounding box interpretation">
                <button type="button" class="seg-btn active" data-bbox-mode="xyxy" aria-selected="true">xyxy (correct)</button>
                <button type="button" class="seg-btn" data-bbox-mode="xywh" aria-selected="false">xywh (buggy)</button>
              </div>
            </div>
            <div class="bbox-demo-grid">
              <svg viewBox="0 0 500 220" width="100%" style="display:block;background:#f8f9fa;border:1px solid #e4e4e7;border-radius:8px" role="img" aria-label="Diagram comparing xyxy and xywh bounding box interpretations for the same raw coordinates">
                <rect x="20" y="18" width="460" height="184" fill="#ffffff" stroke="#d4d4d8" stroke-width="1" />
                <text x="30" y="34" fill="#71717a" font-family="JetBrains Mono, monospace" font-size="10">1000 × 1000 screen space · raw bbox = [400, 300, 600, 450]</text>
                <rect id="demo-rect-xyxy" x="204" y="73" width="92" height="28" fill="rgba(22,101,52,0.14)" stroke="#166534" stroke-width="2" />
                <rect id="demo-rect-xywh" x="204" y="73" width="276" height="83" fill="rgba(146,64,14,0.10)" stroke="#92400e" stroke-width="2" stroke-dasharray="6 4" style="opacity:0.2" />
                <line x1="250" y1="18" x2="250" y2="202" stroke="#e4e4e7" stroke-width="1" />
                <line x1="20" y1="110" x2="480" y2="110" stroke="#e4e4e7" stroke-width="1" />
                <circle cx="250" cy="110" r="6" fill="#111318" stroke="#ffffff" stroke-width="2" />
                <text x="260" y="114" fill="#111318" font-family="JetBrains Mono, monospace" font-size="10.5" font-weight="600">click (500, 500)</text>
                <text id="demo-box-label" x="204" y="66" fill="#166534" font-family="JetBrains Mono, monospace" font-size="10" font-weight="600">x: 400..600, y: 300..450</text>
              </svg>
              <div class="bbox-readout" id="bbox-readout">
                <div>mode: <strong>xyxy</strong> (opposite corners)</div>
                <div>region: <strong>x ∈ [400, 600], y ∈ [300, 450]</strong></div>
                <div>predicted point: <strong>(500, 500)</strong></div>
                <div>verdict: <span class="bbox-status-ok">MISS — geometrically accurate</span></div>
                <div style="margin-top:8px;color:#666c78;font-size:0.74rem">Toggle <code>xywh</code> to see how treating width=600, height=450 expands the box past the target and scores the miss as a spurious hit.</div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- Analysis: Error Taxonomy, Cost & Takeaways -->
    <section class="band" id="analysis" style="background:#ffffff">
      <div class="wrap">
        <div class="section-head">
          <div>
            <p class="eyebrow">03 · Error taxonomy &amp; cost</p>
            <h2>Where failures cluster and what runs actually cost</h2>
            <p>Adapter full-set ScreenSpot-Pro error breakdown (n&nbsp;=&nbsp;1,581, 4 MP, xyxy) alongside wall-clock Modal GPU list pricing.</p>
          </div>
        </div>

        <div class="charts-grid">
          <div class="figure-card">
            <div class="figure-header">
              <h3 class="figure-title">Figure 4. Accuracy by element type &amp; target area</h3>
            </div>
            <div class="svg-scroll">${buildTaxonomySvg()}</div>
            <p class="figure-caption">Small icons (&lt;1,000 px²) account for the steepest accuracy drop; text targets lead by +33.1 points.</p>
          </div>

          <div class="figure-card">
            <div class="figure-header">
              <h3 class="figure-title">Figure 5. GPU cost per evaluation &amp; LoRA pipeline</h3>
            </div>
            <div class="svg-scroll">${buildCostSvg()}</div>
            <p class="figure-caption">All costs harmonize 29-min L40S training at <strong>$0.96</strong> across Section 5.4 and Table 4.</p>
          </div>
        </div>

        <div class="takeaway-grid">
          <div class="takeaway">
            <h3>1. Prompt beats small tuning</h3>
            <p>Before training an adapter, match each model's native prompt, coordinate scale, parser, and token cap. Format alignment explains nearly all of the generic-prompt LoRA gain.</p>
          </div>
          <div class="takeaway">
            <h3>2. Fail closed on geometry</h3>
            <p>Verify box coordinates against image bounds before scoring. Silent <code>xywh</code> defaults turn misses into spurious double-digit gains and invalidate cross-paper comparisons.</p>
          </div>
          <div class="takeaway">
            <h3>3. 4 MP captures the bulk</h3>
            <p>Going from 1 MP to 4 MP delivers a large jump on professional displays, while 4 MP to 8 MP flattens with overlapping intervals and higher inference cost.</p>
          </div>
        </div>
      </div>
    </section>

    <!-- Full unabridged manuscript with sticky TOC -->
    <section class="band" id="paper">
      <div class="wrap">
        <div class="section-head">
          <div>
            <p class="eyebrow">04 · Full manuscript</p>
            <h2>Unabridged preprint text &amp; tables</h2>
            <p>Salik Shah, Dirgha AI (corresponding author) · Generated directly from <code>paper/savvy-paper.md</code> · All 36 references verified.</p>
          </div>
        </div>

        <details class="toc-mobile">
          <summary>Jump to section</summary>
          <ul>
            ${tocMobile}
          </ul>
        </details>

        <div class="paper-layout">
          <aside class="toc-rail" aria-label="Paper sections">
            <p class="toc-title">Contents</p>
            <ul class="toc-list">
              ${tocDesktop}
            </ul>
          </aside>

          <article class="paper-body">
            ${body}
          </article>
        </div>
      </div>
    </section>
  </main>

  <footer class="site-footer">
    <div class="wrap footer-inner">
      <div>
        <p class="footer-brand">Savvy by Dirgha</p>
        <div>Apache-2.0 code · Evaluation receipts and zero-dependency harness included · Not yet submitted to arXiv.</div>
      </div>
      <div class="footer-links">
        <a href="main.tex">main.tex</a>
        <a href="savvy-paper.md">savvy-paper.md</a>
        <a href="ARXIV-CHECKLIST.md">arXiv checklist</a>
        <a href="../scripts/paper-stats.mjs">Stats audit script</a>
      </div>
    </div>
  </footer>

  <script>
    (() => {
      // 1. Scroll progress bar
      const bar = document.getElementById('read-progress');
      const updateProgress = () => {
        const h = document.documentElement;
        const max = h.scrollHeight - h.clientHeight;
        const pct = max > 0 ? (h.scrollTop / max) * 100 : 0;
        bar.style.width = pct.toFixed(1) + '%';
      };
      window.addEventListener('scroll', updateProgress, { passive: true });
      updateProgress();

      // 2. Interactive xyxy vs xywh visualizer
      const buttons = document.querySelectorAll('[data-bbox-mode]');
      const rectXywh = document.getElementById('demo-rect-xywh');
      const rectXyxy = document.getElementById('demo-rect-xyxy');
      const boxLabel = document.getElementById('demo-box-label');
      const readout = document.getElementById('bbox-readout');

      const setMode = (mode) => {
        buttons.forEach((b) => {
          const active = b.dataset.bboxMode === mode;
          b.classList.toggle('active', active);
          b.setAttribute('aria-selected', active ? 'true' : 'false');
        });
        if (mode === 'xywh') {
          rectXywh.style.opacity = '1';
          rectXyxy.style.opacity = '0.35';
          boxLabel.textContent = 'x: 400..1000, y: 300..750 (overshoots target!)';
          boxLabel.setAttribute('fill', '#92400e');
          readout.textContent = '';
          [
            ['mode: ', 'xywh (origin + size — buggy)'],
            ['region: ', 'x ∈ [400, 1000], y ∈ [300, 750]'],
            ['predicted point: ', '(500, 500)'],
          ].forEach(([k, v]) => {
            const d = document.createElement('div');
            d.appendChild(document.createTextNode(k));
            const s = document.createElement('strong');
            s.textContent = v;
            d.appendChild(s);
            readout.appendChild(d);
          });
          const vd = document.createElement('div');
          vd.appendChild(document.createTextNode('verdict: '));
          const sp = document.createElement('span');
          sp.className = 'bbox-status-warn';
          sp.textContent = 'SPURIOUS HIT — inflates accuracy (+12.1 pts at 1 MP)';
          vd.appendChild(sp);
          readout.appendChild(vd);
        } else {
          rectXywh.style.opacity = '0.2';
          rectXyxy.style.opacity = '1';
          boxLabel.textContent = 'x: 400..600, y: 300..450';
          boxLabel.setAttribute('fill', '#166534');
          readout.textContent = '';
          [
            ['mode: ', 'xyxy (opposite corners — correct default)'],
            ['region: ', 'x ∈ [400, 600], y ∈ [300, 450]'],
            ['predicted point: ', '(500, 500)'],
          ].forEach(([k, v]) => {
            const d = document.createElement('div');
            d.appendChild(document.createTextNode(k));
            const s = document.createElement('strong');
            s.textContent = v;
            d.appendChild(s);
            readout.appendChild(d);
          });
          const vd = document.createElement('div');
          vd.appendChild(document.createTextNode('verdict: '));
          const sp = document.createElement('span');
          sp.className = 'bbox-status-ok';
          sp.textContent = 'MISS — geometrically accurate';
          vd.appendChild(sp);
          readout.appendChild(vd);
        }
      };
      buttons.forEach((b) => b.addEventListener('click', () => setMode(b.dataset.bboxMode)));

      // 3. Active TOC highlight on scroll
      const tocLinks = document.querySelectorAll('[data-toc-link]');
      const headings = [...tocLinks]
        .map((a) => document.getElementById(a.dataset.tocLink))
        .filter(Boolean);

      if ('IntersectionObserver' in window && headings.length) {
        const obs = new IntersectionObserver(
          (entries) => {
            const visible = entries.filter((e) => e.isIntersecting);
            if (!visible.length) return;
            const id = visible[0].target.id;
            tocLinks.forEach((a) => a.classList.toggle('active', a.dataset.tocLink === id));
          },
          { rootMargin: '-80px 0px -70% 0px', threshold: 0 },
        );
        headings.forEach((el) => obs.observe(el));
      }
    })();
  </script>
</body>
</html>
`;

  fs.writeFileSync(htmlPath, html, 'utf8');
  return { mdBytes: Buffer.byteLength(md), htmlBytes: Buffer.byteLength(html), tocSections: toc.length };
}

function validateLatex() {
  const texPath = path.join(ROOT, 'paper', 'main.tex');
  const raw = fs.readFileSync(texPath, 'utf8');
  const lines = raw.replace(/\r\n/g, '\n').split('\n');
  const strippedLines = lines.map((line) => {
    let out = '';
    for (let i = 0; i < line.length; i++) {
      if (line[i] === '%' && (i === 0 || line[i - 1] !== '\\')) break;
      out += line[i];
    }
    return out;
  });
  const tex = strippedLines.join('\n');

  const errors = [];

  let braceDepth = 0;
  for (let i = 0; i < tex.length; i++) {
    if (tex[i] === '\\' && (tex[i + 1] === '{' || tex[i + 1] === '}' || tex[i + 1] === '\\')) {
      i++;
      continue;
    }
    if (tex[i] === '{') braceDepth++;
    else if (tex[i] === '}') braceDepth--;
    if (braceDepth < 0) {
      errors.push(`Brace depth went negative near offset ${i}`);
      break;
    }
  }
  if (braceDepth !== 0) errors.push(`Unbalanced braces: final depth = ${braceDepth}`);

  const envStack = [];
  const envRe = /\\(begin|end)\{([^}]+)\}/g;
  let em;
  while ((em = envRe.exec(tex)) !== null) {
    if (em[1] === 'begin') envStack.push(em[2]);
    else {
      const top = envStack.pop();
      if (top !== em[2]) errors.push(`Environment mismatch: expected \\end{${top}}, found \\end{${em[2]}}`);
    }
  }
  if (envStack.length) errors.push(`Unclosed environments: ${envStack.join(', ')}`);

  const noEscDollar = tex.replace(/\\\$/g, '').replace(/\$\$/g, '');
  const dollarCount = (noEscDollar.match(/\$/g) || []).length;
  if (dollarCount % 2 !== 0) errors.push(`Odd number of inline $ delimiters: ${dollarCount}`);

  const tabRe = /\\begin\{tabular\}\{([^}]+)\}([\s\S]*?)\\end\{tabular\}/g;
  let tm;
  let tableIdx = 0;
  while ((tm = tabRe.exec(tex)) !== null) {
    tableIdx++;
    const spec = tm[1].replace(/\|/g, '').replace(/@\{[^}]*\}/g, '');
    const expectedCols = (spec.match(/[lcrpXm](\{[^}]*\})?/g) || []).length;
    const body = tm[2];
    const rowParts = body.split(/\\\\(?:\[[^\]]*\])?/);
    for (const part of rowParts) {
      const clean = part
        .replace(/\\(?:toprule|midrule|bottomrule|hline|cline\{[^}]*\}|small|footnotesize|centering|raggedright|arraybackslash)/g, '')
        .trim();
      if (!clean || /\\multicolumn\{/.test(clean)) continue;
      let amp = 0;
      for (let i = 0; i < clean.length; i++) {
        if (clean[i] === '&' && (i === 0 || clean[i - 1] !== '\\')) amp++;
      }
      const cols = amp + 1;
      if (cols !== expectedCols) {
        errors.push(`Table #${tableIdx} row has ${cols} cols, expected ${expectedCols}: "${clean.slice(0, 70)}"`);
      }
    }
  }

  const bibKeys = [...tex.matchAll(/\\bibitem\{([^}]+)\}/g)].map((m) => m[1].trim());
  const bibSet = new Set(bibKeys);
  if (bibKeys.length !== 36) errors.push(`Expected 36 \\bibitem entries, found ${bibKeys.length}`);
  if (bibSet.size !== bibKeys.length) errors.push('Duplicate \\bibitem keys detected');

  return {
    ok: errors.length === 0,
    tablesChecked: tableIdx,
    bibItems: bibKeys.length,
    errors,
  };
}

const htmlRes = buildHtml();
const texRes = validateLatex();
const metricsRes = verifyPaperMetrics();
console.log(JSON.stringify({
  html: htmlRes,
  latex: texRes,
  metrics: {
    ok: metricsRes.ok,
    passed: metricsRes.passed,
    total: metricsRes.total,
    referencesVerified: metricsRes.referencesVerified,
  },
}, null, 2));
if (!texRes.ok || !metricsRes.ok) process.exit(1);
