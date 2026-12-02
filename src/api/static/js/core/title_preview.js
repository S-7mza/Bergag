/**
 * Best-in-class Title Readability & Preview System
 * 1. Desktop: Zero-delay floating popover ONLY when a title is actually truncated/clamped.
 * 2. Mobile / Touch: Inline 1-tap expand/collapse toggle via [data-title-expand] without leaving the page.
 * Works across Alpine.js, HTMX, and legacy index.html via pure event delegation.
 */
(function () {
    if (window.__bergagTitlePreviewInit) return;
    window.__bergagTitlePreviewInit = true;

    let popover = null;
    let activeTarget = null;
    let hideTimer = null;

    function ensurePopover() {
        if (popover) return popover;
        popover = document.createElement('div');
        popover.id = 'bergag-title-popover';
        popover.setAttribute('role', 'tooltip');
        popover.className = 'bergag-title-popover';
        popover.style.display = 'none';
        document.body.appendChild(popover);
        return popover;
    }

    function isOverflowing(el) {
        if (!el) return false;
        return (el.scrollHeight > el.clientHeight + 2) || (el.scrollWidth > el.clientWidth + 2);
    }

    function positionPopover(el) {
        const pop = ensurePopover();
        const rect = el.getBoundingClientRect();
        const vw = window.innerWidth;
        const vh = window.innerHeight;
        const margin = 12;

        pop.style.display = 'block';
        pop.style.visibility = 'hidden';
        pop.style.left = '0px';
        pop.style.top = '0px';

        const popRect = pop.getBoundingClientRect();
        const preferAbove = rect.top > popRect.height + 20;
        let top = preferAbove ? (rect.top - popRect.height - 8) : (rect.bottom + 8);
        if (top + popRect.height > vh - margin) {
            top = Math.max(margin, rect.top - popRect.height - 8);
        }
        top = Math.max(margin, top);

        let left = rect.left;
        if (left + popRect.width > vw - margin) {
            left = vw - popRect.width - margin;
        }
        left = Math.max(margin, left);

        pop.style.left = `${Math.round(left)}px`;
        pop.style.top = `${Math.round(top)}px`;
        pop.style.visibility = 'visible';
        pop.classList.add('is-visible');
    }

    function showPopoverFor(el) {
        if (window.matchMedia && window.matchMedia('(hover: none)').matches) return;
        const fullTitle = (el.getAttribute('data-full-title') || el.textContent || '').trim();
        if (!fullTitle || !isOverflowing(el)) return;

        clearTimeout(hideTimer);
        activeTarget = el;
        const pop = ensurePopover();
        const meta = (el.getAttribute('data-title-meta') || '').trim();

        pop.innerHTML = '';
        const titleNode = document.createElement('div');
        titleNode.className = 'bergag-title-popover-text';
        titleNode.textContent = fullTitle;
        pop.appendChild(titleNode);

        if (meta) {
            const metaNode = document.createElement('div');
            metaNode.className = 'bergag-title-popover-meta';
            metaNode.textContent = meta;
            pop.appendChild(metaNode);
        }

        positionPopover(el);
    }

    function hidePopover(immediate = false) {
        clearTimeout(hideTimer);
        if (!popover) return;
        const doHide = () => {
            if (!popover) return;
            popover.classList.remove('is-visible');
            popover.style.display = 'none';
            activeTarget = null;
        };
        if (immediate) doHide();
        else hideTimer = setTimeout(doHide, 80);
    }

    document.addEventListener('pointerenter', (e) => {
        const el = e.target && e.target.closest ? e.target.closest('[data-full-title]') : null;
        if (el) showPopoverFor(el);
    }, true);

    document.addEventListener('pointerleave', (e) => {
        const el = e.target && e.target.closest ? e.target.closest('[data-full-title]') : null;
        if (el && el === activeTarget) hidePopover(false);
    }, true);

    document.addEventListener('focusin', (e) => {
        const el = e.target && e.target.closest ? e.target.closest('[data-full-title]') : null;
        if (el) showPopoverFor(el);
    }, true);

    document.addEventListener('focusout', (e) => {
        const el = e.target && e.target.closest ? e.target.closest('[data-full-title]') : null;
        if (el && el === activeTarget) hidePopover(true);
    }, true);

    window.addEventListener('scroll', () => hidePopover(true), { passive: true, capture: true });

    // 1-tap inline expand/collapse support for [data-title-expand] buttons
    document.addEventListener('click', (e) => {
        const btn = e.target && e.target.closest ? e.target.closest('[data-title-expand]') : null;
        if (!btn) return;
        e.preventDefault();
        e.stopPropagation();
        const wrapper = btn.closest('[data-title-box]');
        const textEl = wrapper ? wrapper.querySelector('[data-full-title]') : null;
        if (!textEl) return;
        const expanded = textEl.classList.toggle('is-expanded');
        if (expanded) {
            textEl.classList.remove('line-clamp-2', 'line-clamp-3', 'truncate');
            btn.textContent = 'Réduire ▴';
        } else {
            textEl.classList.add('line-clamp-2');
            btn.textContent = 'Voir tout ▾';
        }
    });
})();
