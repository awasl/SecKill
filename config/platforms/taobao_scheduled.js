// 只读官网显示的商品行、订单汇总和收货信息。无法唯一识别时拒绝操作。
(({visible, disabled, compact, checkout, submit, boxes, controls, rowFor, itemFor, status,
   statusDetail, containsDeep, locateCartCheckout, locateSubmitButton, resolveActionButton}, key) => {
    const cart = location.host === 'cart.taobao.com';
    let choices = new WeakMap();
    const interactive = 'button, a, [role=button], #J_Go, #J_SmallSubmit, #submitOrder, input[type=submit], input';
    const product = 'a[href*="item.taobao.com"], a[href*="detail.tmall.com"]';
    const titles = '[class*="itemTitle" i], [class*="item-title" i], [class*="productTitle" i]';
    const specs = '[class*="sku" i], [class*="prop" i], [class*="spec" i], [class*="variant" i], ' +
        '[aria-label="商品规格"], [aria-label="规格"]';
    const amountGroup = '[class*="quantity" i], [class*="itemAmount" i], [class*="item-amount" i], ' +
        '[class*="amountWrap" i], [aria-label="商品数量"], [aria-label="购买数量"], [aria-label="数量"]';
    const quantities = `${amountGroup}, :is(${amountGroup}) input, input[type=number], ` +
        'input[class*="amount" i], input[name="quantity" i], input[name="amount" i], [role="spinbutton"]';
    const label = el => compact(el.innerText || el.value || '');
    const shown = (root, selector) => [...root.querySelectorAll(selector)].filter(visible);
    const clean = text => text.trim().replace(/\s+/g, ' ');
    const limitHint = '[class*="limit" i], [class*="max" i], [class*="quota" i], ' +
        'input[name*="max" i], input[name*="limit" i], input[name*="quota" i], ' +
        '[aria-label*="限购"], [aria-label*="上限"], [aria-label*="最多"]';
    const quantityLabel = /^(?:商品|购买)?数量\s*[：:]?\s*(\d+)\s*件?$/;
    let pending = null;
    let frozen = false;
    let selectionChanged = false;
    let submitter = null;
    let allowFormSubmitUntil = 0;
    let submittedFormObserved = false;
    let used = false;
    let released = Boolean(window.__secKillReleased);

    function links(row) {
        return shown(row, product).filter(el => el.protocol === 'https:' &&
            !el.username && !el.password && ['item.taobao.com', 'detail.tmall.com'].includes(el.host));
    }

    // 只比较同一行的官方商品链接和具名属性。标识全程使用十进制字符串。
    function identifier(row, anchors, name) {
        const query = [];
        for (const anchor of anchors) {
            for (const [key, value] of new URL(anchor.href).searchParams) {
                const lower = key.toLowerCase();
                if ((name === 'item' && lower === 'id') || lower === name + 'id' || lower === name + '_id')
                    query.push(value);
            }
        }
        const attrs = [`data-${name}-id`, `data-${name}id`, `data-${name}_id`];
        const nodes = [row, ...shown(row, attrs.map(key => `[${key}]`).join(','))];
        const attributes = nodes.flatMap(node => attrs.filter(key => node.hasAttribute(key))
            .map(key => node.getAttribute(key)));
        const values = [...query, ...attributes];
        const source = query.length && attributes.length ? 'both' : query.length ? 'link' : 'attribute';
        return {values, source};
    }

    function readQuantity(row, field) {
        // 限购文案、上限属性和加减按钮都不能提供当前件数。
        const excluded = 'button, a, [role=button], input[type=checkbox], ' + limitHint;
        function inside(el, selector) {
            const node = el.closest(selector);
            return node !== row && row.contains(node);
        }
        const counters = shown(row, quantities).filter(el => !inside(el, excluded));
        const labels = shown(row, 'span, div, p, label, output, td').filter(el =>
            quantityLabel.test(el.innerText.trim()) && !el.querySelector('input, button, a') &&
            !inside(el, excluded + ', ' + titles + ', ' + specs));
        const nodes = [...new Set([...counters, ...labels])];
        const amounts = nodes.filter(el => !nodes.some(other => other !== el && el.contains(other)));
        const values = amounts.map(el => {
            const before = el.previousSibling?.textContent.trim() || el.previousElementSibling?.textContent.trim() || '';
            if (el.querySelector(limitHint) || /(?:限购|上限|最多|最大)(?:数量)?\s*[：:]?$/.test(before)) return '';
            if (el.matches('input')) return el.value.trim();
            const text = el.innerText.trim();
            const explicit = text.match(quantityLabel);
            if (explicit) return explicit[1];
            if (shown(el, 'button, [role=button]').length === 2) {
                const stepper = text.match(/^[-−－]\s*(\d+)\s*[+＋]$/);
                if (stepper) return stepper[1];
            }
            return text.replace(/^[×xX]\s*/, '').replace(/\s*件$/, '');
        });
        const control = amounts[0];
        const input = control?.matches('input');
        const value = values[0];
        const valid = /^[1-9]\d*$/.test(value) && Number.isSafeInteger(Number(value)) &&
            (!input || (['text', 'number', 'tel'].includes(control.type) && control.validity.valid &&
                (!control.max || Number(value) <= Number(control.max))));
        const mismatch = counters.some(el => el.hasAttribute('aria-valuenow') &&
            el.getAttribute('aria-valuenow') !== value);
        return field('quantity', values, input ? 'input' : 'text', valid, amounts.length > 1 || mismatch);
    }

    function readItem(row) {
        const anchors = links(row);
        const fields = {};
        function field(name, values, source, valid, conflict = false, count = values.length) {
            let state = 'ok';
            if (!values.length) state = 'missing';
            else if (conflict || new Set(values).size > 1) state = 'conflict';
            else if (!valid) state = 'invalid';
            fields[name] = {state, source, count};
            return state === 'ok' ? values[0] : null;
        }
        const positive = value => /^[1-9]\d*$/.test(value);
        const itemId = identifier(row, anchors, 'item');
        const skuId = identifier(row, anchors, 'sku');
        const id = field('id', itemId.values, itemId.source, anchors.length && positive(itemId.values[0]));
        const sku = field('sku', skuId.values, skuId.source, positive(skuId.values[0]));
        const linkText = anchors.map(a => clean(a.innerText)).filter(Boolean);
        const rowText = shown(row, titles).map(el => clean(el.innerText)).filter(Boolean);
        const titleSource = linkText.length && rowText.length ? 'link-text' : linkText.length ? 'link' : 'text';
        const title = field('title', [...linkText, ...rowText], titleSource, true);

        // 外层行本身也可能有 sku 类名，只在行内去掉重复嵌套的规格文本。
        const parts = shown(row, specs).filter(el => !el.querySelector(`${boxes}, ${product}, ${quantities}`));
        const variants = parts.filter(el => !parts.some(other => other !== el && other.contains(el)))
            .map(el => clean(el.innerText)).filter(Boolean);
        const dimensions = variants.map(value => value.match(/^([^：:]+)[：:]\s*\S/)?.[1].trim());
        const ambiguous = variants.length > 1 &&
            (dimensions.includes(undefined) || new Set(dimensions).size !== variants.length);
        const variant = field('variant', variants.length ? [variants.join(' ')] : [], 'text',
            !variants.some(value => /请选择规格|请选择属性|加载中/.test(value)), ambiguous, variants.length);

        const qty = readQuantity(row, field);
        if (!id || !sku || !title || !variant || !qty) return {error: 'item', fields};
        return {item: {id, sku, title, variant, quantity: Number(qty)}};
    }

    function readCart() {
        if (selectionChanged) return {error: 'changed'};
        const items = [];
        const rows = [];
        for (const box of controls(document)) {
            if (!box.checked && box.getAttribute('aria-checked') !== 'true') continue;
            const row = rowFor(box);
            if (!row) {
                if (box.closest('label')?.innerText.includes('全选') ||
                    box.closest('[class*="selectAll" i], [class*="shopHeader" i], [class*="shopInfo" i]')) continue;
                return {error: 'unknown-row'};
            }
            const current = itemFor(box);
            if (current.unavailable) return {error: 'unavailable'};
            const parsed = readItem(row);
            if (parsed.error) return parsed;
            const item = parsed.item;
            // 勾选可能更新优惠文字或重绘复选框。只在首次核对前允许同一行替换已移除的控件。
            const choice = choices.get(row);
            if (!choice || (choice.box !== box && (frozen || choice.box.isConnected))) return {error: 'reselect'};
            if (!choice.item) return {error: 'incomplete-at-click'};
            if (choice.item.quantity !== item.quantity) return {error: 'quantity-changed'};
            if (JSON.stringify(choice.item) !== JSON.stringify(item)) return {error: 'item-changed'};
            choice.box = box;
            items.push(item);
            rows.push(row);
        }
        if (!items.length) return {error: 'unselected'};
        const counts = [...compact(document.body.innerText).matchAll(
            /已选(?:择)?(?:商品)?[：:]?(\d+)(?:件|个)|结算[（(](\d+)[）)]/g
        )].map(m => Number(m[1] || m[2]));
        if (!counts.length || counts.some(n => n !== items.length)) return {error: 'count'};
        return {items, rows};
    }

    // 确认订单页按用户指令直奔立即支付/立即结算/提交按钮，只做轻量级实付金额读取供上限保护。
    function tryReadOrderTotal() {
        const lines = (document.body?.innerText || '').split('\n').map(clean);
        const compactLines = lines.map(compact).filter(Boolean);
        const totalLabelOnly = /^(?:实付款?|应付(?:金额|款)?|实付金额|需付款|支付金额)(?:[（(][^）)]{1,12}[）)])?[：:]?$/;
        const currencyOnly = /^[¥￥]\d[\d,]*(?:\.\d{1,2})?$/;
        const numberOnly = /^\d[\d,]*(?:\.\d{1,2})?$/;
        const merged = [];
        for (let i = 0; i < compactLines.length; i++) {
            if (totalLabelOnly.test(compactLines[i]) && i + 1 < compactLines.length &&
                currencyOnly.test(compactLines[i + 1])) {
                merged.push(compactLines[i] + compactLines[i + 1]);
                i++;
            } else if (totalLabelOnly.test(compactLines[i]) && i + 2 < compactLines.length &&
                /^[¥￥]$/.test(compactLines[i + 1]) && numberOnly.test(compactLines[i + 2])) {
                merged.push(compactLines[i] + compactLines[i + 1] + compactLines[i + 2]);
                i += 2;
            } else {
                merged.push(compactLines[i]);
            }
        }
        const totals = merged.filter(line => /实付|应付金额|需付款|应付款|支付金额/.test(line));
        const values = [];
        for (const line of totals) {
            const match = line.match(/^(?:实付款?|应付(?:金额|款)?|实付金额|需付款|支付金额)(?:[（(][^）)]{1,12}[）)])?[：:]?[¥￥](\d[\d,]*(?:\.\d{1,2})?)$/);
            if (match) values.push(match[1].replace(/,/g, ''));
        }
        if (!values.length) return '';
        let best = values[0];
        let bestVal = Number(best);
        for (const val of values.slice(1)) {
            const num = Number(val);
            if (num > bestVal) {
                best = val;
                bestVal = num;
            }
        }
        return best;
    }

    function readOrder() {
        return {quickSubmit: true, total: tryReadOrderTotal()};
    }

    function buildCheckoutInfo(found) {
        return {
            state: found.state,
            source: found.source,
            count: found.count,
            reason: found.reason,
            iframes: found.iframes || 0,
            shadows: found.shadows || 0,
            cashierBlocked: Boolean(found.cashierBlocked),
            keywordCount: found.keywordCount || 0,
            tagCounts: found.tagCounts || {},
        };
    }

    function deepElementFromPoint(doc, x, y) {
        let hit = doc.elementFromPoint(x, y);
        while (hit && hit.shadowRoot && typeof hit.shadowRoot.elementFromPoint === 'function') {
            const inner = hit.shadowRoot.elementFromPoint(x, y);
            if (!inner || inner === hit) break;
            hit = inner;
        }
        return hit;
    }

    function computeClickPoint(el) {
        if (!el || !el.isConnected) return null;
        const doc = el.ownerDocument || document;
        const inSubframe = doc !== document;
        if (inSubframe) {
            const frame = doc.defaultView?.frameElement;
            if (!frame) return null;
            const fr0 = frame.getBoundingClientRect();
            const er0 = el.getBoundingClientRect();
            const fwin = doc.defaultView;
            if (fr0.top < 0 || fr0.bottom > window.innerHeight ||
                er0.top < 0 || er0.bottom > (fwin?.innerHeight || window.innerHeight)) {
                frame.scrollIntoView({block: 'center', inline: 'center'});
                el.scrollIntoView({block: 'center', inline: 'center'});
            }
            const fr = frame.getBoundingClientRect();
            const er = el.getBoundingClientRect();
            if (er.width <= 0 || er.height <= 0) return null;
            const x = fr.left + er.left + er.width / 2;
            const y = fr.top + er.top + er.height / 2;
            if (x < 0 || y < 0 || x > window.innerWidth || y > window.innerHeight) return null;
            const hit = deepElementFromPoint(doc, er.left + er.width / 2, er.top + er.height / 2);
            if (hit && !containsDeep(el, hit) && !containsDeep(hit, el)) return null;
            return {x, y, subframe: true};
        }
        let rect = el.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) return null;
        if (rect.top < 0 || rect.left < 0 ||
            rect.bottom > window.innerHeight || rect.right > window.innerWidth) {
            el.scrollIntoView({block: 'center', inline: 'center'});
            rect = el.getBoundingClientRect();
        }
        const x = rect.left + rect.width / 2;
        const y = rect.top + rect.height / 2;
        if (x < 0 || y < 0 || x > window.innerWidth || y > window.innerHeight) return null;
        const hit = deepElementFromPoint(document, x, y);
        if (!hit || (!containsDeep(el, hit) && !containsDeep(hit, el))) return null;
        return {x, y, subframe: false};
    }

    function parseCentsStrict(raw) {
        if (typeof raw !== 'string') return null;
        const m = raw.trim().match(/^(\d+)(?:\.(\d{1,2}))?$/);
        if (!m) return null;
        const cents = Number(m[1]) * 100 + Number((m[2] || '').padEnd(2, '0'));
        return Number.isSafeInteger(cents) && cents > 0 ? cents : null;
    }

    function isLoggedInDom() {
        const text = document.body?.innerText || '';
        return !/请登录|请先登录|扫码登录|密码登录|安全验证/.test(text) &&
            (text.includes('退出登录') ||
             !!document.querySelector('.site-nav-login-info-nick')?.getClientRects().length);
    }

    function inspect(allowPresaleDisabled = false) {
        const det = statusDetail();
        if (det.state !== (cart ? 'cart' : 'review')) return {error: '页面状态发生变化，请检查登录、库存和验证提示'};
        const raw = cart ? readCart() : readOrder();
        if (raw.error) return raw;
        const rows = raw.rows || [];
        const data = cart ? {items: raw.items} : raw;
        if (cart) {
            const keys = data.items.map(item => item.id + '/' + item.sku);
            if (new Set(keys).size !== keys.length) return {error: 'duplicate'};
            data.items.sort((a, b) => (a.id + '/' + a.sku).localeCompare(b.id + '/' + b.sku));
        }
        const found = cart ? locateCartCheckout(rows) : (det.foundSubmit || locateSubmitButton(false));
        const checkoutInfo = buildCheckoutInfo(found);
        if (cart) {
            if (found.state === 'missing') return {error: 'checkout-missing', checkout: checkoutInfo};
            if (found.state === 'ambiguous') return {error: 'checkout-ambiguous', checkout: checkoutInfo};
            if (found.state === 'disabled' && (!allowPresaleDisabled || found.reason !== 'not-on-sale')) {
                return {error: 'checkout-disabled', checkout: checkoutInfo};
            }
        } else if (found.state !== 'ready') {
            return {error: 'submit-' + found.state, checkout: checkoutInfo};
        }
        return {data, button: found.button, checkout: checkoutInfo};
    }

    const attachedWindows = new WeakSet();
    function handleClick(event) {
        if (released || window.__secKillReleased) return;
        const target = event.composedPath?.()[0] || event.target;
        const direct = target.closest?.(boxes);
        // 部分页面在关联标签上处理勾选，阻止浏览器向原生复选框转发 click。
        let box = direct;
        if (cart && !box && !target.closest?.(interactive)) {
            const linked = target.closest?.('label')?.control;
            if (linked?.matches('input[type=checkbox]')) box = linked;
        }
        if (cart && box && event.isTrusted && !pending && !used) {
            if (frozen) selectionChanged = true;
            const row = rowFor(box);
            if (!row) {
                // 店铺级勾选或全选不能继承旧的逐行选择。
                choices = new WeakMap();
                return;
            }
            let selecting = box.getAttribute('aria-checked') === 'false';
            if (box.matches('input')) selecting = direct ? box.checked : !box.checked;
            const [control] = controls(row);
            if (selecting && !itemFor(control).unavailable) {
                choices.set(row, {box: control, item: readItem(row).item});
            } else choices.delete(row);
            return;
        }
        const button = (pending && containsDeep(pending.button, target))
            ? pending.button
            : resolveActionButton(target, cart);
        if (!pending && !button) return;
        const permit = pending;
        pending = null;
        let accepted = false;
        try {
            if (permit && event.isTrusted && event.detail === 1 && button === permit.button) {
                const view = inspect(false);
                const elapsed = Date.now() - permit.start;
                accepted = elapsed >= 0 && elapsed < permit.ttl && view.checkout?.state === 'ready' &&
                    view.button === button && JSON.stringify(view.data) === permit.data;
                if (accepted) {
                    used = true;
                    submitter = button;
                    allowFormSubmitUntil = Date.now() + 5000;
                    window.secKillAccepted(key, cart ? 'checkout' : 'submit');
                    setTimeout(() => { submitter = null; }, 0);
                }
            }
        } finally {
            if (!accepted) {
                event.preventDefault();
                event.stopImmediatePropagation();
            }
        }
    }
    function handleSubmit(event) {
        if (released || window.__secKillReleased) return;
        if (submitter && (event.submitter === submitter || !event.submitter)) {
            submitter = null;
            allowFormSubmitUntil = 0;
            submittedFormObserved = true;
            return;
        }
        if (used && allowFormSubmitUntil && Date.now() <= allowFormSubmitUntil) {
            allowFormSubmitUntil = 0;
            submittedFormObserved = true;
            return;
        }
        event.preventDefault();
        event.stopImmediatePropagation();
    }
    function attachWindow(win) {
        if (!win || attachedWindows.has(win)) return;
        attachedWindows.add(win);
        win.addEventListener('click', handleClick, true);
        win.addEventListener('submit', handleSubmit, true);
    }
    attachWindow(window);

    window.secKillRelease = token => {
        if (token !== key) return false;
        released = true;
        used = true;
        pending = null;
        window.__secKillReleased = true;
        return true;
    };

    window.secKillDisarm = token => {
        if (token !== key) return false;
        pending = null;
        return true;
    };

    const baseStatusInfo = window.secKillStatusInfo;
    window.secKillStatusInfo = current => {
        const info = baseStatusInfo ? baseStatusInfo(current) : {state: status(), reason: 'unknown'};
        return {...info, formSubmitted: Boolean(submittedFormObserved)};
    };

    // 合并到点复核购物车、登录态校验、结算按钮定位、点击许可签发与坐标计算为单次往返。
    window.secKillCartReady = (token, expected, ttl) => {
        if (token !== key || !cart || used || released || window.__secKillReleased) return null;
        const det = statusDetail('waiting');
        if (det.state !== 'cart') return {state: det.state, reason: det.reason || 'unknown'};
        if (!isLoggedInDom()) return {state: 'cart', loggedIn: false};
        const raw = readCart();
        if (raw.error) return {state: 'cart', loggedIn: true, ...raw};
        const items = raw.items;
        const keys = items.map(item => item.id + '/' + item.sku);
        if (new Set(keys).size !== keys.length) return {state: 'cart', loggedIn: true, error: 'duplicate'};
        items.sort((a, b) => (a.id + '/' + a.sku).localeCompare(b.id + '/' + b.sku));
        const found = locateCartCheckout(raw.rows || []);
        const checkoutInfo = buildCheckoutInfo(found);
        if (found.state === 'missing')
            return {state: 'cart', loggedIn: true, error: 'checkout-missing', checkout: checkoutInfo};
        if (found.state === 'ambiguous')
            return {state: 'cart', loggedIn: true, error: 'checkout-ambiguous', checkout: checkoutInfo};
        if (found.state === 'disabled')
            return {state: 'cart', loggedIn: true, error: 'checkout-disabled', checkout: checkoutInfo};
        frozen = true;
        const data = {items};
        let point = null;
        let armed = false;
        if (expected && ttl > 0 && !pending && found.button &&
            JSON.stringify(data) === JSON.stringify(expected)) {
            point = computeClickPoint(found.button);
            if (point) {
                attachWindow(found.button.ownerDocument?.defaultView);
                pending = {button: found.button, data: JSON.stringify(expected), start: Date.now(), ttl};
                armed = true;
            }
        }
        return {state: 'cart', loggedIn: true, items, checkout: checkoutInfo, armed, point};
    };

    // 合并确认订单页状态轮询、按钮就绪定位、轻量实付读取、上限预检、许可签发与坐标计算为单次往返。
    window.secKillReviewProbe = (token, currentPhase, allowArm, ttl, limitCents) => {
        if (token !== key || cart || used || released || window.__secKillReleased) return null;
        const det = statusDetail(currentPhase || 'checkout');
        if (det.state !== 'review') return {state: det.state, reason: det.reason || 'unknown'};
        const found = det.foundSubmit || locateSubmitButton(false);
        const checkoutInfo = buildCheckoutInfo(found);
        if (found.state !== 'ready') {
            return {state: 'review', error: 'submit-' + found.state, checkout: checkoutInfo};
        }
        const total = tryReadOrderTotal();
        const data = {quickSubmit: true, total};
        let point = null;
        let armed = false;
        const parsedCents = total ? parseCentsStrict(total) : null;
        const overLimit = parsedCents !== null && limitCents > 0 && parsedCents > limitCents;
        if (allowArm && !overLimit && ttl > 0 && !pending && found.button) {
            point = computeClickPoint(found.button);
            if (point) {
                attachWindow(found.button.ownerDocument?.defaultView);
                pending = {button: found.button, data: JSON.stringify(data), start: Date.now(), ttl};
                armed = true;
            }
        }
        return {state: 'review', quickSubmit: true, total, checkout: checkoutInfo, armed, point};
    };

    // Python 只向本任务的当前文档签发一次很短的点击许可。滚动、悬浮或鼠标按下
    // 都可能改变价格，故在官网收到 click 之前还要对照整份快照。
    window.secKillScheduled = (token, expected, ttl, allowPresaleDisabled = false) => {
        if (token !== key || used || released || window.__secKillReleased) return null;
        const view = inspect(!expected && Boolean(allowPresaleDisabled));
        if (view.error) return expected ? null : view;
        if (!expected) {
            // 只有完整核对成功后才锁定选择，读取失败时允许本人重新勾选。
            if (cart) frozen = true;
            return cart ? {items: view.data.items, checkout: view.checkout} : {...view.data, checkout: view.checkout};
        }
        if (!view.data || !view.button || view.checkout?.state !== 'ready' ||
            pending || JSON.stringify(view.data) !== JSON.stringify(expected)) return null;
        attachWindow(view.button.ownerDocument?.defaultView);
        pending = {button: view.button, data: JSON.stringify(expected), start: Date.now(), ttl};
        return view.button;
    };
})
