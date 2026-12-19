/**
 * Best-in-class Title Readability & Preview System
 * 1. Desktop: Zero-delay floating popover ONLY when a title is actually truncated/clamped.
 * 2. Mobile / Touch:
 *    - Prevents accidental native text-selection on long-press (via CSS @media (hover: none)).
 *    - 280ms Long-Press (touch-and-hold) shows a floating full-title preview card without opening the row.
 *    - 1-Tap inline expand/collapse toggle via [data-title-expand] without leaving the page.
 */
(function () {
    if (window.__bergagTitlePreviewInit) return;
    window.__bergagTitlePreviewInit = true;

    let popover = null;
    let activeTarget = null;
    let hideTimer = null;
    let touchTimer = null;
    let touchStartX = 0;
    let touchStartY = 0;
    let suppressNextClick = false;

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

    function showPopoverFor(el, { isTouch = false } = {}) {
        if (!isTouch && window.matchMedia && window.matchMedia('(hover: none)').matches) return;
        const fullTitle = (el.getAttribute('data-full-title') || el.textContent || '').trim();
        const alwaysPreview = el.hasAttribute('data-preview-always');
        if (!fullTitle || (!alwaysPreview && !isOverflowing(el))) return;

        clearTimeout(hideTimer);
        activeTarget = el;
        const pop = ensurePopover();
        pop.classList.toggle('is-touch', isTouch);
        const meta = (el.getAttribute('data-title-meta') || '').trim();

        pop.innerHTML = '';
        const titleNode = document.createElement('div');
        titleNode.className = 'bergag-title-popover-text';
        titleNode.textContent = fullTitle;
        pop.appendChild(titleNode);

        if (meta || isTouch) {
            const metaNode = document.createElement('div');
            metaNode.className = 'bergag-title-popover-meta';
            metaNode.textContent = isTouch
                ? (meta ? `${meta} · Toucher pour fermer` : 'Toucher pour fermer')
                : meta;
            pop.appendChild(metaNode);
        }

        positionPopover(el);
    }

    function hidePopover(immediate = false) {
        clearTimeout(hideTimer);
        if (!popover) return;
        const doHide = () => {
            if (!popover) return;
            popover.classList.remove('is-visible', 'is-touch');
            popover.style.display = 'none';
            activeTarget = null;
        };
        if (immediate) doHide();
        else hideTimer = setTimeout(doHide, 80);
    }

    function clearTouchTimer() {
        if (touchTimer) {
            clearTimeout(touchTimer);
            touchTimer = null;
        }
    }

    // Desktop hover & keyboard focus
    document.addEventListener('pointerenter', (e) => {
        if (e.pointerType === 'touch') return;
        const el = e.target && e.target.closest ? e.target.closest('[data-full-title]') : null;
        if (el) showPopoverFor(el, { isTouch: false });
    }, true);

    document.addEventListener('pointerleave', (e) => {
        if (e.pointerType === 'touch') return;
        const el = e.target && e.target.closest ? e.target.closest('[data-full-title]') : null;
        if (el && el === activeTarget) hidePopover(false);
    }, true);

    document.addEventListener('focusin', (e) => {
        const el = e.target && e.target.closest ? e.target.closest('[data-full-title]') : null;
        if (el) showPopoverFor(el, { isTouch: false });
    }, true);

    document.addEventListener('focusout', (e) => {
        const el = e.target && e.target.closest ? e.target.closest('[data-full-title]') : null;
        if (el && el === activeTarget) hidePopover(true);
    }, true);

    // Mobile touch-and-hold (280ms long-press) without selecting text or navigating
    document.addEventListener('touchstart', (e) => {
        if (popover && popover.classList.contains('is-touch')) {
            if (!e.target || !e.target.closest || !e.target.closest('#bergag-title-popover')) {
                hidePopover(true);
            }
        }
        const el = e.target && e.target.closest ? e.target.closest('[data-full-title]') : null;
        if (!el || (!el.hasAttribute('data-preview-always') && !isOverflowing(el)) || !e.touches || e.touches.length !== 1) return;

        touchStartX = e.touches[0].clientX;
        touchStartY = e.touches[0].clientY;
        clearTouchTimer();
        touchTimer = setTimeout(() => {
            touchTimer = null;
            suppressNextClick = true;
            setTimeout(() => { suppressNextClick = false; }, 450);
            if (navigator.vibrate) {
                try { navigator.vibrate(12); } catch (err) {}
            }
            showPopoverFor(el, { isTouch: true });
        }, 280);
    }, { passive: true, capture: true });

    document.addEventListener('touchmove', (e) => {
        if (!touchTimer || !e.touches || !e.touches.length) return;
        const dx = Math.abs(e.touches[0].clientX - touchStartX);
        const dy = Math.abs(e.touches[0].clientY - touchStartY);
        if (dx > 8 || dy > 8) {
            clearTouchTimer();
        }
    }, { passive: true, capture: true });

    document.addEventListener('touchend', () => clearTouchTimer(), { passive: true, capture: true });
    document.addEventListener('touchcancel', () => clearTouchTimer(), { passive: true, capture: true });

    window.addEventListener('scroll', () => hidePopover(true), { passive: true, capture: true });

    // Suppress accidental row click right after a long-press preview, or dismiss touch popover
    document.addEventListener('click', (e) => {
        if (suppressNextClick) {
            suppressNextClick = false;
            e.preventDefault();
            e.stopPropagation();
            return;
        }
        if (popover && popover.classList.contains('is-touch')) {
            if (e.target && e.target.closest && e.target.closest('#bergag-title-popover')) {
                e.preventDefault();
                e.stopPropagation();
                hidePopover(true);
                return;
            }
        }

        // 1-tap inline expand/collapse support for [data-title-expand] buttons
        const btn = e.target && e.target.closest ? e.target.closest('[data-title-expand]') : null;
        if (!btn) return;
        e.preventDefault();
        e.stopPropagation();
        const wrapper = btn.closest('[data-title-box]');
        const textEl = wrapper ? wrapper.querySelector('[data-full-title]') : null;
        if (!textEl) return;

        if (!textEl.dataset.clampClass) {
            textEl.dataset.clampClass = textEl.classList.contains('line-clamp-3') ? 'line-clamp-3' : 'line-clamp-2';
        }
        const clampCls = textEl.dataset.clampClass;
        const expanded = textEl.classList.toggle('is-expanded');
        if (expanded) {
            textEl.classList.remove('line-clamp-2', 'line-clamp-3', 'truncate');
            btn.textContent = 'Réduire ▴';
        } else {
            textEl.classList.add(clampCls);
            btn.textContent = 'Voir tout ▾';
        }
    }, true);
})();
