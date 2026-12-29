/**
 * BergagMarkdown — Zero-dependency GFM Markdown + Chart renderer for AI Strategy & Brief views.
 * Supports:
 *  - Headings (#..####), blockquotes & alerts (> [!NOTE]/[!WARNING]/...), horizontal rules
 *  - Ordered (1.) and unordered (-/*) nested lists + task checkboxes (- [ ] / - [x])
 *  - GFM Tables with column alignments (:---, :---:, ---:) + semantic risk/verdict badges
 *  - Fenced code blocks (```json auto-collapsible for Mostachar system_updates, ```mermaid charts)
 *  - Unicode / ASCII diagrams & bar charts preserved cleanly in monospace non-wrapping blocks
 *  - Inline formatting (**bold**, *italic*, ~~strike~~, `code`, [links](https://...))
 *  - Progressive Mermaid.js SVG rendering via renderChartsIn(container)
 */
(function (global) {
    'use strict';

    function escapeHtml(s) {
        return String(s || '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;');
    }

    function escapeAttr(s) {
        return escapeHtml(s).replace(/"/g, '&quot;');
    }

    let _renderOpts = { allowImages: true, allowedHosts: null };

    function sanitizeUrl(rawUrl) {
        const trimmed = String(rawUrl || '').trim();
        if (!/^(https?:\/\/|mailto:|\/)/i.test(trimmed)) {
            return '';
        }
        if (Array.isArray(_renderOpts.allowedHosts) && /^https?:\/\//i.test(trimmed)) {
            try {
                const host = new URL(trimmed).hostname.toLowerCase();
                if (!_renderOpts.allowedHosts.includes(host)) return '';
            } catch (_) {
                return '';
            }
        }
        return trimmed;
    }

    function sanitizeImageUrl(rawUrl) {
        if (_renderOpts.allowImages === false) return '';
        const trimmed = String(rawUrl || '').trim();
        if (/^(https?:\/\/|\/api\/tenders\/)/i.test(trimmed)) return trimmed;
        if (/^data:image\/(?:png|jpeg|jpg|webp|gif);base64,[a-z0-9+/=]+$/i.test(trimmed)) return trimmed;
        return '';
    }

    function formatInline(rawEscapedText) {
        if (!rawEscapedText) return '';
        const placeholders = [];
        const hold = (html) => {
            const idx = placeholders.length;
            placeholders.push(html);
            return `\u0000BH${idx}\u0000`;
        };

        // Preserve inline code spans first so markdown markers inside `...` aren't parsed
        let out = String(rawEscapedText).replace(/`([^`]+)`/g, (_, code) =>
            hold(`<code class="bergag-md-code">${code}</code>`)
        );

        // Safe Markdown images ![alt](url) before [label](url) links
        out = out.replace(/!\[([^\]]*)\]\(([^)\s]+)\)/g, (m, alt, url) => {
            const safe = sanitizeImageUrl(url.replace(/&amp;/g, '&'));
            if (!safe) return alt || '';
            return hold(`<img src="${escapeAttr(safe)}" alt="${escapeAttr(alt || 'image')}" loading="lazy" class="my-2 max-w-full rounded-xl border border-slate-700/70 shadow-sm">`);
        });

        // Safe links [label](url)
        out = out.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (m, label, url) => {
            const safe = sanitizeUrl(url.replace(/&amp;/g, '&'));
            if (!safe) return label;
            return hold(`<a href="${escapeAttr(safe)}" target="_blank" rel="noopener noreferrer" class="bergag-md-link">${label}</a>`);
        });

        // Bold + italic, bold, italic, strikethrough
        out = out
            .replace(/\*\*\*(.+?)\*\*\*/g, '<strong><em>$1</em></strong>')
            .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
            .replace(/__(.+?)__/g, '<strong>$1</strong>')
            .replace(/(^|[^\w*])\*([^*\n]+?)\*(?=[^\w*]|$)/g, '$1<em>$2</em>')
            .replace(/~~(.+?)~~/g, '<del>$1</del>');

        // Highlight explicit inline status keywords when standalone uppercase tokens inside bold or brackets
        out = out.replace(/<strong>(NO-GO|GO|À ÉTUDIER|CRITIQUE|ÉLEVÉ|MOYEN|FAIBLE|CLÔTURÉ|ANNULÉ|INFRUCTUEUX|ATTRIBUÉ)([^<]*)<\/strong>/gi,
            (full, kw, rest) => {
                const upper = kw.toUpperCase();
                let cls = 'bergag-md-pill-info';
                if (/NO-GO|CRITIQUE|ÉLEVÉ|ANNULÉ/.test(upper)) cls = 'bergag-md-pill-danger';
                else if (/GO|ATTRIBUÉ|FAIBLE/.test(upper)) cls = 'bergag-md-pill-ok';
                else if (/MOYEN|À ÉTUDIER|CLÔTURÉ|INFRUCTUEUX/.test(upper)) cls = 'bergag-md-pill-warn';
                return `<span class="bergag-md-pill ${cls}">${kw}${rest}</span>`;
            }
        );

        return out.replace(/\u0000BH(\d+)\u0000/g, (_, idx) => placeholders[Number(idx)] || '');
    }

    function formatTableCell(cellText) {
        const plain = String(cellText || '').trim();
        // Exact single-token risk/verdict cell becomes a crisp pill badge (like Image 1: Moyen / Élevé / Faible / NO-GO)
        if (/^(NO-GO|GO|Élevé|Élevée|Critique|Moyen|Moyenne|Faible|Conforme|Non conforme|Bloquant|Validé|À confirmer|Clôturé|Attribué|Annulé)$/i.test(plain)) {
            const lower = plain.toLowerCase();
            let cls = 'bergag-md-pill-info';
            if (/no-go|élevé|critique|non conforme|bloquant|annulé/.test(lower)) cls = 'bergag-md-pill-danger';
            else if (/^go$|faible|conforme|validé|attribué/.test(lower)) cls = 'bergag-md-pill-ok';
            else if (/moyen|à confirmer|clôturé/.test(lower)) cls = 'bergag-md-pill-warn';
            return `<span class="bergag-md-pill ${cls}">${escapeHtml(plain)}</span>`;
        }
        return formatInline(escapeHtml(plain));
    }

    function isMermaidSource(lang, codeText) {
        const l = (lang || '').toLowerCase();
        if (l === 'mermaid' || l === 'mmd') return true;
        const firstLine = String(codeText || '').trim().split(/\r?\n/)[0] || '';
        return /^(flowchart|graph\s+(TD|TB|BT|RL|LR)|sequenceDiagram|gantt|pie(\s|$)|xychart-beta|stateDiagram|classDiagram|erDiagram|journey|mindmap)\b/.test(firstLine);
    }

    function isAsciiChartLine(rawLine) {
        const s = String(rawLine || '');
        if (!s.trim()) return false;
        // Do NOT match Markdown table pipes like "| col | col |"
        if (/^\s*\|.*\|/.test(s)) return false;
        return /[┌┐└┘├┤┬┴┼═║╔╗╚╝╠╣╦╩╬█▓▒░▄▀■▪▫▲▼►◄]/.test(s)
            || (/─{3,}/.test(s) && !/^[-*_]{3,}$/.test(s.trim()));
    }

    function parseTableRow(line) {
        let s = String(line || '').trim();
        if (s.startsWith('|')) s = s.slice(1);
        if (s.endsWith('|')) s = s.slice(0, -1);
        const cells = [];
        let cur = '';
        for (let i = 0; i < s.length; i++) {
            if (s[i] === '\\' && s[i + 1] === '|') {
                cur += '|';
                i++;
            } else if (s[i] === '|') {
                cells.push(cur.trim());
                cur = '';
            } else {
                cur += s[i];
            }
        }
        cells.push(cur.trim());
        return cells;
    }

    function isTableSeparator(line) {
        const trimmed = String(line || '').trim();
        if (!trimmed.includes('|') && !/^:?-+:?$/.test(trimmed)) return false;
        const cells = parseTableRow(trimmed);
        return cells.length >= 2 && cells.every((c) => /^:?-{2,}:?$/.test(c));
    }

    function parseAlignments(sepLine) {
        return parseTableRow(sepLine).map((c) => {
            if (c.startsWith(':') && c.endsWith(':')) return 'center';
            if (c.endsWith(':')) return 'right';
            return 'left';
        });
    }

    function renderCodeBlock(lang, rawCode) {
        const l = String(lang || '').trim().toLowerCase();
        const codeStr = String(rawCode || '').replace(/\n$/, '');

        if (isMermaidSource(l, codeStr)) {
            const safeSrc = escapeHtml(codeStr);
            return `<div class="bergag-md-chart" data-mermaid-pending="1">` +
                `<div class="bergag-md-chart-hdr"><span>📊 Graphique / Diagramme</span><span class="bergag-md-codelang">mermaid</span></div>` +
                `<div class="mermaid">${safeSrc}</div>` +
                `</div>`;
        }

        // Collapse Mostachar's machine-readable system_updates JSON payload so the report reads cleanly
        const isSystemJson = (l === 'json' || (!l && codeStr.trim().startsWith('{')))
            && (codeStr.includes('"system_updates"') || (codeStr.includes('"verdict"') && codeStr.includes('"line_costs_ht"')));

        let prettyCode = codeStr;
        if (l === 'json' || codeStr.trim().startsWith('{')) {
            try {
                prettyCode = JSON.stringify(JSON.parse(codeStr), null, 2);
            } catch (e) {
                prettyCode = codeStr;
            }
        }

        const preHtml = `<div class="bergag-md-codewrap">` +
            `<div class="bergag-md-codehdr"><span class="bergag-md-codelang">${escapeHtml(l || 'code')}</span></div>` +
            `<pre class="bergag-md-pre"><code>${escapeHtml(prettyCode)}</code></pre>` +
            `</div>`;

        if (isSystemJson) {
            return `<details class="bergag-md-json-collapse">` +
                `<summary class="bergag-md-json-summary"><span>⚙️ Données JSON structurées (Synchronisation Mostachar)</span><span class="bergag-md-json-hint">Cliquer pour afficher / masquer</span></summary>` +
                `<div class="bergag-md-json-body">${preHtml}</div>` +
                `</details>`;
        }
        return preHtml;
    }

    function render(md, options) {
        const prevOpts = _renderOpts;
        _renderOpts = {
            allowImages: options && options.allowImages === false ? false : true,
            allowedHosts: options && Array.isArray(options.allowedHosts) ? options.allowedHosts.map((h) => String(h).toLowerCase()) : null,
        };
        try {
            return _renderInternal(md);
        } finally {
            _renderOpts = prevOpts;
        }
    }

    function _renderInternal(md) {
        const raw = String(md || '').trim();
        if (!raw) {
            return '<p class="bergag-md-empty">Aucun contenu disponible.</p>';
        }

        const lines = raw.split(/\r?\n/);
        const out = [];
        let i = 0;

        while (i < lines.length) {
            const line = lines[i];
            const trimmed = line.trim();

            if (!trimmed) {
                i++;
                continue;
            }

            // 1. Fenced Code Blocks (``` or ~~~)
            const fenceMatch = trimmed.match(/^(```+|~~~+)\s*([a-zA-Z0-9_-]*)\s*$/);
            if (fenceMatch) {
                const fenceChar = fenceMatch[1][0];
                const fenceLen = fenceMatch[1].length;
                const lang = fenceMatch[2] || '';
                const codeLines = [];
                i++;
                const closeRe = new RegExp(`^${fenceChar}{${fenceLen},}\\s*$`);
                while (i < lines.length && !closeRe.test(lines[i].trim())) {
                    codeLines.push(lines[i]);
                    i++;
                }
                if (i < lines.length) i++; // consume closing fence
                out.push(renderCodeBlock(lang, codeLines.join('\n')));
                continue;
            }

            // 2. Unicode / ASCII Charts & Diagrams
            if (isAsciiChartLine(line)) {
                const asciiLines = [line];
                i++;
                while (i < lines.length && (isAsciiChartLine(lines[i]) || (!lines[i].trim() && (i + 1) < lines.length && isAsciiChartLine(lines[i + 1])))) {
                    asciiLines.push(lines[i]);
                    i++;
                }
                out.push(`<div class="bergag-md-chart"><div class="bergag-md-chart-hdr"><span>📈 Graphique visuel</span><span class="bergag-md-codelang">chart</span></div><pre class="bergag-md-ascii">${escapeHtml(asciiLines.join('\n'))}</pre></div>`);
                continue;
            }

            // 3. GFM Tables
            if (trimmed.includes('|') && (i + 1) < lines.length && isTableSeparator(lines[i + 1])) {
                const headers = parseTableRow(line);
                const aligns = parseAlignments(lines[i + 1]);
                i += 2;
                const rows = [];
                while (i < lines.length) {
                    const rowRaw = lines[i].trim();
                    if (!rowRaw || !rowRaw.includes('|')) break;
                    if (isTableSeparator(rowRaw)) { i++; continue; }
                    rows.push(parseTableRow(lines[i]));
                    i++;
                }
                let tbl = '<div class="bergag-md-tablewrap"><table class="bergag-md-table"><thead><tr>';
                headers.forEach((h, idx) => {
                    const al = aligns[idx] || 'left';
                    tbl += `<th style="text-align:${al};">${formatInline(escapeHtml(h))}</th>`;
                });
                tbl += '</tr></thead><tbody>';
                rows.forEach((r) => {
                    tbl += '<tr>';
                    headers.forEach((_, idx) => {
                        const al = aligns[idx] || 'left';
                        tbl += `<td style="text-align:${al};">${formatTableCell(r[idx] || '')}</td>`;
                    });
                    tbl += '</tr>';
                });
                tbl += '</tbody></table></div>';
                out.push(tbl);
                continue;
            }

            // 4. Horizontal Rules
            if (/^([-*_])(?:\s*\1){2,}\s*$/.test(trimmed)) {
                out.push('<hr class="bergag-md-hr">');
                i++;
                continue;
            }

            // 5. Headings (# .. ####)
            const hMatch = trimmed.match(/^(#{1,4})\s+(.*)$/);
            if (hMatch) {
                const lvl = hMatch[1].length;
                out.push(`<h${lvl} class="bergag-md-h${lvl}">${formatInline(escapeHtml(hMatch[2]))}</h${lvl}>`);
                i++;
                continue;
            }

            // 6. Blockquotes & Callouts (> ...)
            if (/^>\s?/.test(trimmed)) {
                const bqLines = [];
                while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
                    bqLines.push(lines[i].trim().replace(/^>\s?/, ''));
                    i++;
                }
                const first = bqLines[0] || '';
                const alertMatch = first.match(/^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$/i);
                let alertCls = '';
                let bodyLines = bqLines;
                if (alertMatch) {
                    const kind = alertMatch[1].toUpperCase();
                    alertCls = ` bergag-md-callout-${kind.toLowerCase()}`;
                    bodyLines = alertMatch[2] ? [alertMatch[2], ...bqLines.slice(1)] : bqLines.slice(1);
                }
                const bodyHtml = bodyLines.map((bl) => bl ? `<p>${formatInline(escapeHtml(bl))}</p>` : '').join('');
                out.push(`<blockquote class="bergag-md-blockquote${alertCls}">${bodyHtml}</blockquote>`);
                continue;
            }

            // 7. Lists (Ordered 1. / Unordered - * • / Task - [ ] - [x]) with sub-items
            const isListStart = (ln) => /^\s*(?:[-*•]\s+|\d+[.)]\s+)/.test(ln);
            if (isListStart(line)) {
                const listItems = [];
                const ordered = /^\s*\d+[.)]\s+/.test(line);
                const baseIndent = (line.match(/^(\s*)/) || ['', ''])[1].length;

                while (i < lines.length) {
                    const cur = lines[i];
                    if (!cur.trim()) {
                        if ((i + 1) < lines.length && isListStart(lines[i + 1])) {
                            i++;
                            continue;
                        }
                        break;
                    }
                    const itemMatch = cur.match(/^(\s*)(?:([-*•])|(\d+[.)]))\s+(.*)$/);
                    if (!itemMatch) {
                        // Continuation line of previous item
                        if (listItems.length > 0 && !/^\s*(#{1,4}\s|>|\||```)/.test(cur)) {
                            listItems[listItems.length - 1].extra.push(cur.trim());
                            i++;
                            continue;
                        }
                        break;
                    }
                    const indent = itemMatch[1].length;
                    const itemOrdered = Boolean(itemMatch[3]);
                    if (indent <= baseIndent && itemOrdered !== ordered) {
                        break;
                    }
                    const content = itemMatch[4];
                    if (indent > baseIndent + 1 && listItems.length > 0) {
                        listItems[listItems.length - 1].sub.push({ ordered: itemOrdered, content });
                    } else {
                        listItems.push({ content, extra: [], sub: [] });
                    }
                    i++;
                }

                const renderLiContent = (text) => {
                    const tChecked = text.match(/^\[([ xX])\]\s+(.*)$/);
                    if (tChecked) {
                        const checked = tChecked[1].toLowerCase() === 'x';
                        return `<label class="bergag-md-task ${checked ? 'is-done' : ''}"><span class="bergag-md-chk">${checked ? '☑' : '☐'}</span><span>${formatInline(escapeHtml(tChecked[2]))}</span></label>`;
                    }
                    return formatInline(escapeHtml(text));
                };

                const tag = ordered ? 'ol' : 'ul';
                const cls = ordered ? 'bergag-md-ol' : 'bergag-md-ul';
                let listHtml = `<${tag} class="${cls}">`;
                listItems.forEach((it) => {
                    const extraHtml = it.extra.length
                        ? `<div class="bergag-md-li-cont">${it.extra.map((x) => formatInline(escapeHtml(x))).join(' ')}</div>`
                        : '';
                    let subHtml = '';
                    if (it.sub.length) {
                        const sTag = it.sub[0].ordered ? 'ol' : 'ul';
                        const sCls = it.sub[0].ordered ? 'bergag-md-ol bergag-md-sub' : 'bergag-md-ul bergag-md-sub';
                        subHtml = `<${sTag} class="${sCls}">` + it.sub.map((s) => `<li>${renderLiContent(s.content)}</li>`).join('') + `</${sTag}>`;
                    }
                    listHtml += `<li>${renderLiContent(it.content)}${extraHtml}${subHtml}</li>`;
                });
                listHtml += `</${tag}>`;
                out.push(listHtml);
                continue;
            }

            // 8. Standalone Verdict / Confidence Badge Row (e.g. "NO-GO – dépôt initial · Confiance : élevée" or "Verdict : NO-GO")
            if (/^(?:\[|\*\*)?(NO-GO|GO|À ÉTUDIER|CONSIDER)(?:\s*[–—-]\s*[^·|\n]{2,40})?(?:\]|\*\*)?(?:\s*[·|•–—-]\s*Confiance\s*:\s*[^|\n]+)?$/i.test(trimmed)) {
                const parts = trimmed.split(/\s*[·|•]\s*/).filter(Boolean);
                const badges = parts.map((part) => {
                    const clean = part.replace(/^\[|\*\*|\]$/g, '').replace(/\*\*$/g, '').trim();
                    let cls = 'bergag-md-pill-info';
                    if (/NO-GO/i.test(clean)) cls = 'bergag-md-pill-danger';
                    else if (/^GO\b/i.test(clean)) cls = 'bergag-md-pill-ok';
                    else if (/confiance|étudier|consider/i.test(clean)) cls = 'bergag-md-pill-warn';
                    return `<span class="bergag-md-pill ${cls}">${escapeHtml(clean)}</span>`;
                }).join(' ');
                out.push(`<div class="bergag-md-badge-row">${badges}</div>`);
                i++;
                continue;
            }

            // 9. Standard Paragraph (merge contiguous plain lines)
            const paraLines = [trimmed];
            i++;
            while (i < lines.length) {
                const nxt = lines[i].trim();
                if (!nxt) break;
                if (/^(#{1,4}\s|>|\s*[-*•]\s|\s*\d+[.)]\s|```+|~~~+|([-*_])(?:\s*\1){2,}\s*$)/.test(nxt)) break;
                if (nxt.includes('|') && (i + 1) < lines.length && isTableSeparator(lines[i + 1])) break;
                if (isAsciiChartLine(lines[i])) break;
                paraLines.push(nxt);
                i++;
            }
            const joined = paraLines.map((pl) => formatInline(escapeHtml(pl))).join('<br>');
            out.push(`<p class="bergag-md-p">${joined}</p>`);
        }

        return `<div class="bergag-md">${out.join('')}</div>`;
    }

    let _mermaidLoading = null;
    function _ensureMermaid() {
        if (typeof global.mermaid !== 'undefined') return Promise.resolve(global.mermaid);
        if (_mermaidLoading) return _mermaidLoading;
        _mermaidLoading = new Promise((resolve) => {
            const s = document.createElement('script');
            s.src = 'https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js';
            s.async = true;
            s.onload = () => resolve(global.mermaid || null);
            s.onerror = () => resolve(null);
            document.head.appendChild(s);
        });
        return _mermaidLoading;
    }

    async function renderChartsIn(container) {
        if (!container) return;
        const nodes = container.querySelectorAll('.mermaid');
        if (!nodes || !nodes.length) return;
        const mm = await _ensureMermaid();
        if (!mm) return;
        const isDark = !document.documentElement.classList.contains('light');
        try {
            mm.initialize({
                startOnLoad: false,
                securityLevel: 'strict',
                theme: isDark ? 'dark' : 'default',
                fontFamily: 'Inter, system-ui, sans-serif',
            });
            for (const node of nodes) {
                if (!node.dataset.mermaidSrc) {
                    node.dataset.mermaidSrc = node.textContent || '';
                } else {
                    node.removeAttribute('data-processed');
                    node.textContent = node.dataset.mermaidSrc;
                }
            }
            if (typeof mm.run === 'function') {
                await mm.run({ nodes: Array.from(nodes) });
            } else if (typeof mm.init === 'function') {
                mm.init(undefined, nodes);
            }
        } catch (err) {
            // Keep clean code text fallback if diagram syntax fails or mermaid is unavailable
        }
    }

    function htmlToMarkdown(htmlString) {
        if (!htmlString || typeof DOMParser === 'undefined') return '';
        const doc = new DOMParser().parseFromString(String(htmlString), 'text/html');
        function walk(node) {
            if (!node) return '';
            if (node.nodeType === 3) return node.nodeValue || '';
            if (node.nodeType !== 1) return '';
            const tag = node.tagName.toLowerCase();
            if (['script', 'style', 'noscript'].includes(tag)) return '';
            const inner = () => Array.from(node.childNodes).map(walk).join('');
            if (tag === 'br') return '\n';
            if (tag === 'hr') return '\n---\n\n';
            if (/^h([1-6])$/.test(tag)) {
                const lvl = '#'.repeat(Number(tag[1]));
                return `\n${lvl} ${inner().trim()}\n\n`;
            }
            if (tag === 'p' || tag === 'div' || tag === 'section') {
                const txt = inner().trim();
                return txt ? `${txt}\n\n` : '';
            }
            if (tag === 'strong' || tag === 'b') {
                const txt = inner().trim();
                return txt ? `**${txt}**` : '';
            }
            if (tag === 'em' || tag === 'i') {
                const txt = inner().trim();
                return txt ? `*${txt}*` : '';
            }
            if (tag === 'del' || tag === 's') {
                const txt = inner().trim();
                return txt ? `~~${txt}~~` : '';
            }
            if (tag === 'pre') {
                const codeEl = node.querySelector('code');
                const langMatch = (codeEl?.className || '').match(/language-([\w-]+)/);
                const lang = langMatch ? langMatch[1] : '';
                const codeTxt = (codeEl ? codeEl.textContent : node.textContent) || '';
                return `\n\`\`\`${lang}\n${codeTxt.replace(/\n+$/, '')}\n\`\`\`\n\n`;
            }
            if (tag === 'code') {
                const txt = (node.textContent || '').trim();
                return txt ? `\`${txt}\`` : '';
            }
            if (tag === 'a') {
                const href = sanitizeUrl(node.getAttribute('href') || '');
                const label = inner().trim() || href;
                return href ? `[${label}](${href})` : label;
            }
            if (tag === 'img') {
                const src = sanitizeImageUrl(node.getAttribute('src') || '');
                const alt = (node.getAttribute('alt') || 'image').trim();
                return src ? `![${alt}](${src})` : '';
            }
            if (tag === 'blockquote') {
                return '\n' + inner().trim().split('\n').map((l) => `> ${l}`).join('\n') + '\n\n';
            }
            if (tag === 'ul' || tag === 'ol') {
                const items = Array.from(node.children).filter((c) => c.tagName?.toLowerCase() === 'li');
                return '\n' + items.map((li, idx) => {
                    const prefix = tag === 'ol' ? `${idx + 1}. ` : '- ';
                    return prefix + walk(li).trim().replace(/\n+/g, ' ');
                }).join('\n') + '\n\n';
            }
            if (tag === 'li') return inner();
            if (tag === 'table') {
                const rows = Array.from(node.querySelectorAll('tr')).map((tr) =>
                    Array.from(tr.children).map((c) => walk(c).trim().replace(/\|/g, '\\|').replace(/\n+/g, ' '))
                ).filter((r) => r.length > 0);
                if (!rows.length) return '';
                const cols = Math.max(...rows.map((r) => r.length));
                const pad = (r) => Array.from({ length: cols }, (_, i) => r[i] || '');
                const head = `| ${pad(rows[0]).join(' | ')} |`;
                const sep = `| ${Array(cols).fill('---').join(' | ')} |`;
                const body = rows.slice(1).map((r) => `| ${pad(r).join(' | ')} |`);
                return `\n${[head, sep, ...body].join('\n')}\n\n`;
            }
            return inner();
        }
        return walk(doc.body).replace(/\n{3,}/g, '\n\n').trim();
    }

    global.BergagMarkdown = {
        render,
        renderChartsIn,
        htmlToMarkdown,
    };
})(window);
