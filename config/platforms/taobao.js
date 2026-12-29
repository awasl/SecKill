// 两种模式共用页面识别，每个浏览器上下文只安装一套点击处理器。
(installScheduled => {
    if (window !== top || location.protocol !== 'https:' ||
        !['cart.taobao.com', 'buy.taobao.com', 'buy.tmall.com',
          'trade.taobao.com', 'trade.tmall.com', 'buyertrade.taobao.com'].includes(location.host)) return;

    const parentDeep = node => {
        if (!node) return null;
        if (node.parentElement) return node.parentElement;
        const root = node.getRootNode?.();
        return root && root.host ? root.host : null;
    };
    const closestDeep = (el, selector) => {
        for (let node = el; node && node.nodeType === 1; node = parentDeep(node)) {
            if (node.matches?.(selector)) return node;
        }
        return null;
    };
    const containsDeep = (ancestor, descendant) => {
        if (!ancestor || !descendant) return false;
        for (let node = descendant; node; node = parentDeep(node)) {
            if (node === ancestor) return true;
        }
        return false;
    };
    function checkAncestorChain(el, cache) {
        if (!el || el.nodeType !== 1) return true;
        if (cache && cache.has(el)) return cache.get(el);
        if (el.matches?.('[hidden], [aria-hidden="true"]')) {
            if (cache) cache.set(el, false);
            return false;
        }
        const win = el.ownerDocument?.defaultView || window;
        const style = win.getComputedStyle(el);
        if (style.display === 'none' || style.visibility !== 'visible' || Number(style.opacity) === 0) {
            if (cache) cache.set(el, false);
            return false;
        }
        if (style.overflow === 'hidden' || style.overflowX === 'hidden' ||
            style.overflowY === 'hidden' || style.overflow === 'clip') {
            const box = el.getBoundingClientRect();
            if (box.width === 0 || box.height === 0) {
                if (cache) cache.set(el, false);
                return false;
            }
        }
        const parent = parentDeep(el);
        let ok;
        if (parent && parent.nodeType === 1) {
            ok = checkAncestorChain(parent, cache);
        } else {
            const frame = win.frameElement;
            ok = frame ? visibleWithCache(frame, cache) : true;
        }
        if (cache) cache.set(el, ok);
        return ok;
    }
    function visibleWithCache(el, cache) {
        if (!el || !el.isConnected) return false;
        const rects = [...el.getClientRects()];
        if (!rects.some(r => r.width > 0 && r.height > 0)) return false;
        return checkAncestorChain(el, cache);
    }
    const visible = el => visibleWithCache(el, null);
    const compact = text => String(text || '').replace(/\s/g, '');
    const buttonText = el => (el?.innerText || el?.value || el?.getAttribute?.('aria-label') || '').trim();
    const checkout = /^(?:去|立即|领券|去领券|用券|合并)?结算(?:[（(]\d+[）)])?$/;
    const checkoutSub = /^(?:[（(]\d+[）)]|\d+件|(?:共|立|已|预计|约)?(?:减|省|优惠)[¥￥]?\d+(?:\.\d{1,2})?元?|含优惠|领券立减.*)$/;
    const presaleLabel = /^(?:未开售|待开售|即将开售|即将开抢|暂不可结算|开售提醒|即将开始|(?:\d+天)?\d{1,2}[:：]\d{2}(?:[:：]\d{2})?后?开(?:售|抢)|距开(?:售|抢).*)$/;
    const presaleHint = /未开售|待开售|即将开售|即将开抢|即将开始|距开售|距开抢|后开售|后开抢|尚未开售|暂未开售|暂不可结算|开售提醒|\d{1,2}[:：]\d{2}\s*开(?:售|抢)/;
    const submit = /^(?:提交订单|确认提交订单|确认提交|立即结算|去结算|确认结算|立即下单|确认下单|提交并付款|提交订单并付款|确认并付款)$/;
    const submitTail = '(?:[（(](?:\\d+|(?:实付|共|含运费)?[¥￥]?\\d[\\d,]*(?:\\.\\d{1,2})?元?)[）)]|\\d+件|共\\d+件|(?:实付|共|含运费)?[¥￥]\\d[\\d,]*(?:\\.\\d{1,2})?元?)*';
    const primarySubmitLabel = new RegExp(`^(?:确认)?(?:提交订单|立即结算|去结算|确认结算|立即下单|确认下单|提交并付款|提交订单并付款|确认并付款)${submitTail}$`);
    const paySubmitLabel = new RegExp(`^(?:立即付款|去付款|立即支付|去支付)${submitTail}$`);
    const submitSub = /^(?:[（(](?:\d+|(?:实付|共|含运费)?[¥￥]?\d[\d,]*(?:\.\d{1,2})?元?)[）)]|\d+件|共\d+件|(?:实付|共|含运费)?[¥￥]\d[\d,]*(?:\.\d{1,2})?元?)$/;
    const cashierModalText = /支付宝收银台|收银台|扫码支付|扫一扫付款|支付密码|输入密码|确认支付密码|刷脸支付/;
    const cashierScreenText = /支付宝收银台|扫码支付|扫一扫付款|支付密码|输入支付密码|确认支付密码|刷脸支付/;
    const verifyChallengeText = /安全验证|滑块验证|请完成验证|验证码|风控/;
    const congestionNoticeText = /网络拥堵|拥堵|前方拥挤|拥挤|排队人数过多|抢购人数过多|购买人数过多|当前访问人数过多/;
    const busyNoticeText = /系统繁忙|服务器繁忙|服务繁忙|当前繁忙|系统开小差|网络繁忙|网络异常|网络开小差/;
    const rateLimitNoticeText = /访问受限|访问过于频繁|操作频繁|请求过于频繁|操作过于频繁|限流/;
    const retryLaterNoticeText = /请稍后再试|稍后再试|请稍后重试|稍后重试/;
    const orderConfirmHosts = ['buy.taobao.com', 'buy.tmall.com'];
    const receipt = /^(?:订单提交成功|下单成功|订单创建成功)[！!。]?(?:订单(?:编号|号)[：:]?\d{8,})?$/;
    const orderNumber = /订单(?:编号|号)[：:]?\d{8,}/;
    const total = /(?:(?:实付款?|应付(?:金额|款)?|实付金额|需付款|支付金额)(?:[（(][^）)\n]{1,12}[）)])?[：:]?[¥￥]?|合计(?:[（(][^）)\n]{1,12}[）)])?[：:]?[¥￥])\d[\d,]*(?:\.\d+)?/g;
    const unavailable = /售罄|售完|库存不足|库存为?0件|无货|缺货|已下架|已失效|无法购买|不可购买|无法配送|暂不支持配送|超出限购/;
    const boxes = 'input[type=checkbox], [role=checkbox]';
    const isContainerGuard = el => !!el.querySelector?.(`${boxes}, a[href*="item.taobao.com"], a[href*="detail.tmall.com"]`);
    const hasDisabledClass = el => {
        if (!el?.classList?.length) return false;
        return [...el.classList].some(cls =>
            /(?:^|[-_]|(?<=[a-z]))disabled(?:$|[-_]|--)/i.test(cls) &&
            !/(?:^|[-_])(?:drag|scroll|hover|touch|select|focus|animation|transition|resize|zoom|swipe|wheel)[-_]?disabled/i.test(cls)
        );
    };
    function disabledReason(el) {
        if (!el) return 'not-found';
        const win = el.ownerDocument?.defaultView || window;
        if (el.matches?.(':disabled') || closestDeep(el, 'fieldset:disabled, button:disabled, input:disabled'))
            return 'native-disabled';
        if (closestDeep(el, '[aria-disabled="true"]')) return 'aria-disabled';
        if (el.hasAttribute?.('disabled') && el.getAttribute('disabled') !== 'false') return 'disabled-attr';
        for (let node = el, depth = 0; node && node.nodeType === 1 && depth < 3; node = parentDeep(node), depth++) {
            const doc = node.ownerDocument || document;
            if (depth > 0 && (node === doc.body || node === doc.documentElement || isContainerGuard(node))) break;
            if (hasDisabledClass(node)) return 'disabled-class';
        }
        const style = win.getComputedStyle(el);
        if (style.pointerEvents === 'none') return 'pointer-events';
        if (style.cursor === 'not-allowed') return 'not-allowed';
        return '';
    }
    const disabled = el => Boolean(disabledReason(el));
    const isSemanticButton = el => Boolean(el.matches?.('button, a, [role="button"], input[type="submit"], input[type="button"]'));
    const isButtonClass = el => {
        if (!el?.classList?.length) return false;
        return [...el.classList].some(cls =>
            (/(?:^|[-_])(?:btn|button)(?:$|[-_]|--)|(?:^|[-_])(?:submit|go|checkout|settle)(?:--|$)|(?:submit|checkout|settle|go|pay|order)[-_]?(?:btn|button)|(?:submitbtn|submitorder|checkoutbtn|settlebtn|gobtn|paybtn)/i.test(cls)) &&
            !/(?:btn|button|submit|go|checkout|settle)[-_]?(?:group|wrap|wrapper|box|bar|list|area|container|row|panel|holder|text|label|icon|detail|info|card|header|title)/i.test(cls)
        );
    };
    const sourceRank = {id: 4, semantic: 3, class: 2, clickable: 1, text: 0};
    function buttonSource(el, cartPage) {
        if (cartPage ? (el.id === 'J_Go' || el.id === 'J_SmallSubmit') : el.id === 'submitOrder') return 'id';
        if (isSemanticButton(el)) return 'semantic';
        if (isButtonClass(el)) return 'class';
        if (el.matches?.('div, span')) {
            const win = el.ownerDocument?.defaultView || window;
            const cursor = win.getComputedStyle(el).cursor;
            if (cursor === 'pointer' || cursor === 'not-allowed' || el.tabIndex >= 0 ||
                typeof el.onclick === 'function' || el.hasAttribute('onclick'))
                return 'clickable';
        }
        return '';
    }
    function classifySubmitLabel(el) {
        const raw = buttonText(el);
        if (!raw) return '';
        const whole = compact(raw);
        if (primarySubmitLabel.test(whole)) return 'primary';
        if (paySubmitLabel.test(whole)) return 'pay-submit';
        const lines = raw.split('\n').map(compact).filter(Boolean);
        const parts = lines.length >= 2 ? lines
            : [...(el.children || [])].filter(visible).map(child => compact(buttonText(child))).filter(Boolean);
        if (parts.length >= 2 && parts.length <= 3 && parts.slice(1).every(part => submitSub.test(part))) {
            if (primarySubmitLabel.test(parts[0])) return 'primary';
            if (paySubmitLabel.test(parts[0])) return 'pay-submit';
        }
        return '';
    }
    function isCashierContext(el, kind, pageText) {
        if (['cashier.alipay.com', 'excashier.alipay.com', 'pay.taobao.com'].includes(location.host)) return true;
        const doc = el.ownerDocument || document;
        if ([...doc.querySelectorAll('input[type="password"]')].some(visible)) return true;
        const modal = closestDeep(el, '[role="dialog"], [class*="modal" i], [class*="dialog" i], [class*="cashier" i]');
        if (modal && cashierModalText.test(compact(modal.innerText || ''))) return true;
        const frameDoc = el.ownerDocument;
        if (frameDoc && frameDoc !== document && cashierModalText.test(compact(frameDoc.body?.innerText || '')))
            return true;
        if (kind === 'pay-submit') {
            if (!orderConfirmHosts.includes(location.host) || cashierScreenText.test(pageText)) return true;
        }
        return false;
    }
    function classifyCheckoutLabel(el) {
        const raw = buttonText(el);
        if (!raw) return '';
        const whole = compact(raw);
        if (checkout.test(whole)) return 'checkout';
        const lines = raw.split('\n').map(compact).filter(Boolean);
        const parts = lines.length >= 2 ? lines
            : [...(el.children || [])].filter(visible).map(child => compact(buttonText(child))).filter(Boolean);
        if (parts.length >= 2 && parts.length <= 3 && checkout.test(parts[0])) {
            if (parts.slice(1).every(part => checkoutSub.test(part))) return 'checkout';
            if (parts.slice(1).some(part => presaleHint.test(part))) return 'presale';
        }
        if (presaleLabel.test(whole)) return 'presale';
        return '';
    }
    const quickCheckoutHint = /结算|开售|开抢|即将开始/;
    const quickSubmitHint = /提交|结算|下单|付款|支付/;
    const rawButtonHint = el => compact(el.textContent || el.value || el.getAttribute?.('aria-label') || '');

    function scanElements(root, includeFrames = false, visCache = null) {
        const nodes = [];
        let iframes = 0;
        let shadows = 0;
        const stack = [root];
        while (stack.length) {
            const scope = stack.pop();
            for (const el of scope.querySelectorAll('*')) {
                if (el.shadowRoot) {
                    shadows++;
                    stack.push(el.shadowRoot);
                }
                if (includeFrames && el.tagName === 'IFRAME' && visibleWithCache(el, visCache)) {
                    try {
                        if (el.contentDocument) {
                            iframes++;
                            stack.push(el.contentDocument);
                        }
                    } catch (_) {
                        // 跨域 iframe 跳过
                    }
                }
                nodes.push(el);
            }
        }
        return {nodes, iframes, shadows};
    }
    function collapseNested(entries) {
        const visited = new Set();
        const result = [];
        for (let i = 0; i < entries.length; i++) {
            if (visited.has(i)) continue;
            const group = [i];
            visited.add(i);
            for (let k = 0; k < group.length; k++) {
                const cur = entries[group[k]].el;
                for (let j = 0; j < entries.length; j++) {
                    if (visited.has(j)) continue;
                    const other = entries[j].el;
                    if (containsDeep(cur, other) || containsDeep(other, cur)) {
                        visited.add(j);
                        group.push(j);
                    }
                }
            }
            const members = group.map(idx => entries[idx]);
            const topRank = Math.max(...members.map(m => sourceRank[m.source]));
            const top = members.filter(m => sourceRank[m.source] === topRank);
            const winner = topRank === 1
                ? (top.find(m => !top.some(o => o !== m && containsDeep(o.el, m.el))) || top[0])
                : (top.find(m => !top.some(o => o !== m && containsDeep(m.el, o.el))) || top[0]);
            result.push(winner);
        }
        return result;
    }
    const summarizeSource = list => {
        if (!list.length) return 'none';
        const unique = [...new Set(list.map(c => c.source))];
        return unique.length === 1 ? unique[0] : 'mixed';
    };
    function locateCartCheckout(selectedRows = []) {
        const itemRows = controls(document).map(rowFor).filter(Boolean);
        const inItemRow = el => itemRows.some(row => containsDeep(row, el));
        const visCache = new WeakMap();
        const {nodes} = scanElements(document, false, visCache);
        const raw = [];
        for (const el of nodes) {
            if (el.id !== 'J_Go' && el.id !== 'J_SmallSubmit' && !quickCheckoutHint.test(rawButtonHint(el)))
                continue;
            if (!visibleWithCache(el, visCache) || inItemRow(el) || isContainerGuard(el)) continue;
            const kind = classifyCheckoutLabel(el);
            if (!kind) continue;
            const source = buttonSource(el, true);
            if (!source) continue;
            if (kind === 'presale' && source === 'clickable') continue;
            raw.push({el, source, kind});
        }
        let candidates = collapseNested(raw);
        if (candidates.length === 2 && candidates.some(c => c.el.id === 'J_Go') &&
            candidates.some(c => c.el.id === 'J_SmallSubmit')) {
            candidates = candidates.filter(c => c.el.id === 'J_Go');
        }
        if (!candidates.length)
            return {state: 'missing', source: 'none', count: 0, reason: 'not-found', button: null};
        if (candidates.length > 1)
            return {state: 'ambiguous', source: summarizeSource(candidates), count: candidates.length,
                    reason: 'multiple', button: null};
        const [cand] = candidates;
        if (cand.kind === 'presale')
            return {state: 'disabled', source: cand.source, count: 1, reason: 'not-on-sale', button: cand.el};
        const reason = disabledReason(cand.el);
        if (reason) {
            let barText = '';
            for (let node = cand.el, depth = 0; node && node.nodeType === 1 && depth < 4; node = parentDeep(node), depth++) {
                if (node === document.body || isContainerGuard(node)) break;
                barText = node.innerText || '';
            }
            const presale = selectedRows.some(row => presaleHint.test(row.innerText || '')) || presaleHint.test(barText);
            return {state: 'disabled', source: cand.source, count: 1,
                    reason: presale ? 'not-on-sale' : reason, button: cand.el};
        }
        return {state: 'ready', source: cand.source, count: 1, reason: 'none', button: cand.el};
    }
    function keywordProbe(nodes, visCache = null) {
        const tagCounts = {};
        let keywordCount = 0;
        const allowedTags = new Set(['button', 'a', 'div', 'span', 'input']);
        for (const el of nodes) {
            const isLeaf = !el.children?.length || el.matches?.('button, a, input');
            if (!isLeaf) continue;
            const hint = rawButtonHint(el);
            if (!hint || !quickSubmitHint.test(hint)) continue;
            if (!visibleWithCache(el, visCache) || isContainerGuard(el)) continue;
            const raw = buttonText(el);
            if (!raw || raw.length > 30) continue;
            if (!/结算|提交|下单|付款|支付/.test(compact(raw))) continue;
            keywordCount++;
            const rawTag = (el.tagName || '').toLowerCase();
            const tag = allowedTags.has(rawTag) ? rawTag : 'other';
            tagCounts[tag] = (tagCounts[tag] || 0) + 1;
        }
        return {keywordCount, tagCounts};
    }

    function locateSubmitButton(withProbe = false) {
        const pageText = compact(document.body?.innerText || '');
        const visCache = new WeakMap();
        const {nodes, iframes, shadows} = scanElements(document, true, visCache);
        const primary = [];
        const primaryTextOnly = [];
        const paySubmit = [];
        const payTextOnly = [];
        let cashierBlocked = false;
        const onOrderConfirm = orderConfirmHosts.includes(location.host);
        for (const el of nodes) {
            if (el.id !== 'submitOrder' && !quickSubmitHint.test(rawButtonHint(el))) continue;
            if (!visibleWithCache(el, visCache) || isContainerGuard(el)) continue;
            const kind = classifySubmitLabel(el);
            if (!kind) continue;
            let source = buttonSource(el, false);
            if (!source && el.matches?.('div, span') && (kind === 'primary' || (kind === 'pay-submit' && onOrderConfirm))) {
                source = 'text';
            }
            if (!source) continue;
            if (isCashierContext(el, kind, pageText)) {
                cashierBlocked = true;
                continue;
            }
            if (kind === 'primary') {
                if (source === 'text') primaryTextOnly.push({el, source, kind});
                else primary.push({el, source, kind});
            } else {
                if (source === 'text') payTextOnly.push({el, source, kind});
                else paySubmit.push({el, source, kind});
            }
        }
        const primaryCollapsed = collapseNested(primary);
        const textCollapsed = primaryCollapsed.length ? [] : collapseNested(primaryTextOnly);
        const payCollapsed = (primaryCollapsed.length || textCollapsed.length) ? [] : collapseNested(paySubmit);
        const payTextCollapsed = (primaryCollapsed.length || textCollapsed.length || payCollapsed.length)
            ? [] : collapseNested(payTextOnly);
        const candidates = primaryCollapsed.length ? primaryCollapsed
            : textCollapsed.length ? textCollapsed
            : payCollapsed.length ? payCollapsed : payTextCollapsed;
        const meta = {iframes, shadows, cashierBlocked};
        if (!candidates.length) {
            const probe = withProbe ? keywordProbe(nodes, visCache) : {keywordCount: 0, tagCounts: {}};
            return {state: 'missing', source: 'none', count: 0,
                    reason: cashierBlocked ? 'cashier-blocked' : 'not-found', button: null, ...meta, ...probe};
        }
        if (candidates.length > 1)
            return {state: 'ambiguous', source: summarizeSource(candidates), count: candidates.length,
                    reason: 'multiple', button: null, ...meta};
        const [cand] = candidates;
        const reason = disabledReason(cand.el);
        if (reason)
            return {state: 'disabled', source: cand.source, count: 1, reason, button: cand.el, ...meta};
        return {state: 'ready', source: cand.source, count: 1, reason: 'none', button: cand.el, ...meta};
    }
    function resolveActionButton(target, cartPage) {
        const itemRows = cartPage ? controls(document).map(rowFor).filter(Boolean) : [];
        const inItemRow = el => itemRows.some(row => containsDeep(row, el));
        for (let node = target; node && node.nodeType === 1; node = parentDeep(node)) {
            const doc = node.ownerDocument || document;
            if (node === doc.body || isContainerGuard(node)) break;
            if (cartPage) {
                if (inItemRow(node)) break;
                const kind = classifyCheckoutLabel(node);
                const src = kind ? buttonSource(node, true) : '';
                if (src && !(kind === 'presale' && src === 'clickable')) {
                    let best = node;
                    let bestRank = sourceRank[src];
                    for (let up = parentDeep(node); up && up.nodeType === 1 && up !== doc.body && !isContainerGuard(up); up = parentDeep(up)) {
                        if (inItemRow(up)) break;
                        const upKind = classifyCheckoutLabel(up);
                        const upSrc = upKind ? buttonSource(up, true) : '';
                        if (!upSrc || (upKind === 'presale' && upSrc === 'clickable')) continue;
                        const rank = sourceRank[upSrc];
                        if (rank > bestRank || (bestRank === 1 && rank === 1)) {
                            best = up;
                            bestRank = rank;
                        }
                    }
                    return best;
                }
            } else {
                const onOrderConfirm = orderConfirmHosts.includes(location.host);
                const text = compact(buttonText(node));
                const kind = classifySubmitLabel(node);
                const isSubmit = Boolean(kind) || submit.test(text) || node.id === 'submitOrder';
                let src = isSubmit ? buttonSource(node, false) : '';
                if (!src && node.matches?.('div, span') && (kind === 'primary' || (kind === 'pay-submit' && onOrderConfirm)))
                    src = 'text';
                if (src) {
                    let best = node;
                    let bestRank = sourceRank[src];
                    for (let up = parentDeep(node); up && up.nodeType === 1 && up !== doc.body && !isContainerGuard(up); up = parentDeep(up)) {
                        const upText = compact(buttonText(up));
                        const upKind = classifySubmitLabel(up);
                        const upSubmit = Boolean(upKind) || submit.test(upText) || up.id === 'submitOrder';
                        let upSrc = upSubmit ? buttonSource(up, false) : '';
                        if (!upSrc && up.matches?.('div, span') && (upKind === 'primary' || (upKind === 'pay-submit' && onOrderConfirm)))
                            upSrc = 'text';
                        if (!upSrc) continue;
                        const rank = sourceRank[upSrc];
                        if (rank > bestRank || (bestRank === 1 && rank === 1)) {
                            best = up;
                            bestRank = rank;
                        }
                    }
                    return best;
                }
            }
        }
        return null;
    }
    const choices = new WeakMap();
    let phase = '';
    let checkedOut = false;
    let submitted = false;
    let reviewedAmount = '';

    function controls(root) {
        return [...root.querySelectorAll(boxes)].filter(el => !el.querySelector(boxes));
    }

    // 从单行勾选框向上找对应商品。店铺、全选或多商品容器都不能代表一行。
    function rowFor(box) {
        for (let row = box.parentElement; row && row !== document.body; row = row.parentElement) {
            if (controls(row).length !== 1) return null;
            const link = [...row.querySelectorAll('a[href]')].find(a =>
                ['item.taobao.com', 'detail.tmall.com'].includes(a.hostname));
            if (!link || !visible(row)) continue;
            // 勾选框和商品链接可能同在标题区，规格和数量在同一商品行的其他列。
            if (installScheduled) {
                const boundary = row.closest('article, li, tr, [role="row"], [data-item-id], [data-itemid], ' +
                    '[class~="cart-item" i], [class~="cartItem" i], [class^="cartItem-" i], ' +
                    '[class~="itemRow" i], [class^="itemRow-" i], [class^="itemWrapper-" i]');
                if (boundary && boundary !== document.body && visible(boundary) &&
                    controls(boundary).length === 1) return boundary;
            }
            return row;
        }
        return null;
    }

    function itemFor(box) {
        const row = rowFor(box);
        if (!row) return null;
        const link = [...row.querySelectorAll('a[href]')].find(a =>
            ['item.taobao.com', 'detail.tmall.com'].includes(a.hostname));
        const qty = row.querySelector('input:not([type=checkbox]):not([type=hidden])');
        return {
            key: [link.href, row.innerText, qty?.value].join('\n'),
            unavailable: disabled(box) || unavailable.test(row.innerText) || qty?.value === '0',
        };
    }

    function selectionError() {
        let selected = 0;
        for (const box of controls(document)) {
            if (!box.checked && box.getAttribute('aria-checked') !== 'true') continue;
            const item = itemFor(box);
            if (!item) {
                // 全选、店铺级复选框可由官网联动；其余未知选中项一律拒绝。
                if (box.closest('label')?.innerText.includes('全选') ||
                    box.closest('[class*="shop" i], [class*="selectAll" i]')) continue;
                return 'reselect';
            }
            if (item.unavailable) return 'stock';
            if (choices.get(box) !== item.key) return 'reselect';
            selected++;
        }
        // 虚拟滚动或分页可能藏有已选商品，要求官网汇总与逐行选择相符。
        const numbers = compact(document.body.innerText).matchAll(
            /已选(?:择)?(?:商品)?[：:]?(\d+)(?:件|个)|结算[（(](\d+)[）)]/g
        );
        const totals = [...numbers].map(match => Number(match[1] || match[2]));
        if (!selected || !totals.length || totals.some(total => total !== selected)) return 'reselect';
        return '';
    }

    function classifyBusyReason(text) {
        if (congestionNoticeText.test(text)) return 'congestion-text';
        if (busyNoticeText.test(text)) return 'busy-text';
        if (rateLimitNoticeText.test(text)) return 'rate-limit-text';
        if (retryLaterNoticeText.test(text)) return 'retry-later-text';
        return '';
    }

    function statusDetail(currentPhase = null) {
        if (currentPhase !== null) phase = currentPhase;
        if (!document.body) return {state: 'loading', reason: 'loading', foundSubmit: null};
        const text = compact(document.body.innerText);
        // 1. 提交后支付/收银台最高优先，不被短暂拥堵或稍后重试提示遮蔽。
        if (phase === 'result') {
            const hasCashierFrame = [...document.querySelectorAll('iframe[src*="alipay.com"],iframe[src*="cashier"]')]
                .some(visible);
            if (hasCashierFrame) return {state: 'cashier', reason: 'cashier-frame', foundSubmit: null};
            const hasCashierModal = [...document.querySelectorAll('[role="dialog"],[class*="modal" i],[class*="dialog" i],[class*="cashier" i]')]
                .some(el => visible(el) && cashierModalText.test(compact(el.innerText || '')));
            if (hasCashierModal) return {state: 'cashier', reason: 'cashier-modal', foundSubmit: null};
            if (cashierScreenText.test(text))
                return {state: 'cashier', reason: 'cashier-screen', foundSubmit: null};
        }
        // 2. 真正的安全验证（验证 DOM 或明确安全验证/风控文案），始终高于拥堵/繁忙/稍后重试提示。
        if ([...document.querySelectorAll('iframe[src*="captcha"],iframe[src*="punish"],#nocaptcha')].some(visible))
            return {state: 'challenge', reason: 'captcha-dom', foundSubmit: null};
        if (verifyChallengeText.test(text))
            return {state: 'challenge', reason: 'verify-text', foundSubmit: null};
        // 3. 登录失效。
        if ([...document.querySelectorAll('iframe[src*="login.taobao.com"],input[type=password]')].some(visible))
            return {state: 'login', reason: 'login-dom', foundSubmit: null};
        if (/请(?:先|重新)?登[录陆]|未登录|扫码登录|密码登录|登录已?(?:失效|过期|超时)/.test(text))
            return {state: 'login', reason: 'login-text', foundSubmit: null};
        // 4. 提交后明确失败文案，不被「请稍后再试」等提示遮蔽。
        if (phase === 'result' && /订单提交失败|下单失败|订单创建失败/.test(text))
            return {state: 'failed', reason: 'order-failed-text', foundSubmit: null};
        // 5. 提交后明确成功回执与订单号，不被残留的拥堵/稍后重试提示遮蔽。
        if (orderNumber.test(text)) {
            // 只认本次提交之后出现的回执，不从帮助文案或历史列表推断成功。
            const confirmation = document.body.innerText.split('\n').some(line => receipt.test(compact(line)));
            if (phase === 'result' && confirmation && location.host !== 'cart.taobao.com' &&
                !/历史订单|订单列表|全部订单/.test(text))
                return {state: 'receipt', reason: 'order-receipt', foundSubmit: null};
            if (phase !== 'result') return {state: 'unknown', reason: 'unknown', foundSubmit: null};
        }
        if (location.host === 'cart.taobao.com') {
            if (checkedOut && !text.includes('提交订单'))
                return {state: 'loading', reason: 'loading', foundSubmit: null};
            if (/购物车(?:里|内)?(?:还是|是|为)?空(?:空如也|的)?|购物车暂无商品/.test(text))
                return {state: 'empty', reason: 'unknown', foundSubmit: null};
            if (!checkedOut) {
                const items = controls(document).map(itemFor).filter(Boolean);
                if (items.length && items.every(item => item.unavailable))
                    return {state: 'stock', reason: 'unavailable-text', foundSubmit: null};
                if (items.length && (text.includes('结算') || locateCartCheckout().state !== 'missing'))
                    return {state: 'cart', reason: 'none', foundSubmit: null};
                const busyReason = classifyBusyReason(text);
                if (busyReason) return {state: 'busy', reason: busyReason, foundSubmit: null};
                return {state: 'unknown', reason: 'unknown', foundSubmit: null};
            }
        }
        if (unavailable.test(text)) return {state: 'stock', reason: 'unavailable-text', foundSubmit: null};
        const busyReason = classifyBusyReason(text);
        if (phase === 'result') {
            if (busyReason) return {state: 'busy', reason: busyReason, foundSubmit: null};
            return {state: 'unknown', reason: 'awaiting-result', foundSubmit: null};
        }
        const checks = reviewChecks(text, false);
        if (installScheduled) {
            if (!checks.submitCue) {
                if (busyReason) return {state: 'busy', reason: busyReason, foundSubmit: checks.foundSubmit};
                return {state: 'unknown', reason: 'unknown', foundSubmit: checks.foundSubmit};
            }
            return {state: 'review', reason: 'none', foundSubmit: checks.foundSubmit};
        }
        if (!checks.amount || !checks.header || !checks.item || !checks.submitCue) {
            if (busyReason) return {state: 'busy', reason: busyReason, foundSubmit: checks.foundSubmit};
            return {state: 'unknown', reason: 'unknown', foundSubmit: checks.foundSubmit};
        }
        if (!reviewedAmount) reviewedAmount = checks.amount;
        return {
            state: reviewedAmount === checks.amount ? 'review' : 'changed',
            reason: reviewedAmount === checks.amount ? 'none' : 'unknown',
            foundSubmit: checks.foundSubmit,
        };
    }

    function status() {
        return statusDetail().state;
    }

    function reviewChecks(text, withProbe = false) {
        const foundSubmit = locateSubmitButton(withProbe);
        if (installScheduled) {
            const submitCue = foundSubmit.state === 'ready' || foundSubmit.state === 'ambiguous';
            return {amount: '', header: true, item: true, submitCue, foundSubmit};
        }
        const amount = text.match(total)?.join('|') || '';
        const header = /确认订单|核对订单|收货地址|订单信息|订单明细|付款明细/.test(text);
        const item = /商品信息|商品明细|商品清单|宝贝|数量|规格|小计|共\d+件/.test(text) ||
            [...document.querySelectorAll('a[href*="item.taobao.com"], a[href*="detail.tmall.com"]')].some(visible);
        const submitCue = foundSubmit.state !== 'missing' || /提交订单|确认提交/.test(text);
        return {amount, header, item, submitCue, foundSubmit};
    }

    window.secKillReviewDiagnostic = () => {
        if (!document.body) return {missing: ['body'], submit: null};
        const checks = reviewChecks(compact(document.body.innerText), true);
        const missing = [];
        if (!installScheduled) {
            if (!checks.amount) missing.push('amount');
            if (!checks.header) missing.push('header');
            if (!checks.item) missing.push('item');
        }
        if (!checks.submitCue) missing.push('submit');
        const found = checks.foundSubmit;
        return {
            missing,
            submit: {
                state: found.state,
                source: found.source,
                count: found.count,
                reason: found.reason,
                iframes: found.iframes,
                shadows: found.shadows,
                cashierBlocked: Boolean(found.cashierBlocked),
                keywordCount: found.keywordCount ?? 0,
                tagCounts: found.tagCounts || {},
            },
        };
    };

    window.secKillStatusInfo = current => {
        const det = statusDetail(current);
        if (current === 'start' && det.state === 'cart') phase = 'cart';
        if (current === 'checkout' && det.state === 'review') phase = 'review';
        return {state: det.state, reason: det.reason || 'unknown', formSubmitted: false};
    };

    window.secKillStatus = current => window.secKillStatusInfo(current).state;

    if (installScheduled) {
        installScheduled({visible, disabled, disabledReason, compact, checkout, submit, boxes,
                          controls, rowFor, itemFor, status, statusDetail, containsDeep,
                          locateCartCheckout, locateSubmitButton, resolveActionButton});
        return;
    }

    window.addEventListener('click', event => {
        const target = event.composedPath?.()[0] || event.target;
        const box = target.closest?.(boxes);
        if (phase === 'cart' && box && event.isTrusted) {
            // 原生输入在 click 前改变 checked，自定义控件由站点处理 click 后更新。
            const selecting = box.matches('input') ? box.checked : box.getAttribute('aria-checked') === 'false';
            const item = itemFor(box);
            if (selecting && item && !item.unavailable) choices.set(box, item.key);
            else choices.delete(box);
            return;
        }
        const cartPage = location.host === 'cart.taobao.com';
        const button = resolveActionButton(target, cartPage);
        if (!button) return;
        const label = compact(buttonText(button));
        let error;
        let action;
        if (cartPage && classifyCheckoutLabel(button)) {
            action = 'checkout';
            if (classifyCheckoutLabel(button) !== 'checkout' || checkedOut || phase !== 'cart' || status() !== 'cart')
                error = 'invalid';
            else error = selectionError();
        } else if (classifySubmitLabel(button) || submit.test(label) || button.id === 'submitOrder') {
            action = 'submit';
            const state = status();
            const submitKind = classifySubmitLabel(button);
            const blockedCashier = submitKind ? isCashierContext(button, submitKind, compact(document.body?.innerText || '')) : false;
            if (state === 'changed') {
                reviewedAmount = '';
                error = 'changed';
            } else if (submitted || blockedCashier || !(submitKind || submit.test(label)) || phase !== 'review' || state !== 'review') {
                error = 'invalid';
            }
        } else {
            return;
        }
        if (!event.isTrusted || event.detail > 1 || disabled(button) || !visible(button)) error = 'invalid';
        if (error) {
            event.preventDefault();
            event.stopImmediatePropagation();
            window.secKillAction(error);
            return;
        }
        if (action === 'checkout') checkedOut = true;
        if (action === 'submit') submitted = true;
        window.secKillAction(action);
    }, true);
})
