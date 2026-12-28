// 只读官网显示的商品行、订单汇总和收货信息。无法唯一识别时拒绝操作。
(({visible, disabled, compact, checkout, submit, boxes, controls, rowFor, itemFor, status,
   containsDeep, locateCartCheckout, locateSubmitButton, resolveActionButton}, key) => {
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
    let used = false;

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

    // 限定到最小的完整商品行，同一行的图片和标题可能各有一个链接。
    function hasQuantityCue(row) {
        if (shown(row, quantities).length) return true;
        return shown(row, 'span, div, p, label, output, td').some(el =>
            !el.querySelector('input, button, a') && quantityLabel.test(el.innerText.trim()));
    }

    function readOrder() {
        const rows = new Set();
        const foundLinks = links(document);
        for (const link of foundLinks) {
            let row = link.parentElement;
            while (row && row !== document.body &&
                   !(shown(row, specs).length && hasQuantityCue(row))) row = row.parentElement;
            if (!row || row === document.body) return {error: '订单中存在无法核对的商品'};
            rows.add(row);
        }
        const items = [];
        for (const row of rows) {
            const parsed = readItem(row);
            if (parsed.error) return {error: 'order-item', fields: parsed.fields};
            items.push(parsed.item);
        }
        if (!items.length) return {error: '订单商品 ID、SKU、规格或数量不明确'};
        const text = compact(document.body.innerText);
        const counts = [...text.matchAll(/共(?:计)?(\d+)件(?:商品|宝贝)?/g)].map(m => Number(m[1]));
        const expectedTotal = items.reduce((sum, item) => sum + item.quantity, 0);
        if (!counts.length || counts.some(n => n !== expectedTotal))
            return {error: '订单商品总件数缺失或不一致'};

        const lines = document.body.innerText.split('\n').map(clean);
        const field = re => {
            const hits = lines.filter(line => re.test(line));
            return hits.length === 1 ? hits[0].replace(re, '').trim() : '';
        };
        const address = field(/^(?:寄送至|收货地址)\s*[：:]\s*/);
        const recipient = field(/^收货人\s*[：:]\s*/);
        const missingPrompt = /暂无收货地址|无收货地址|没有收货地址|您还没有收货地址|未设置收货地址|收货地址为空|请先?(?:添加|新增|设置|填写|选择)收货地址/;
        const placeholder = /请选择|待填写|请填写|新增地址|请添加|无收货地址/;
        if (missingPrompt.test(text) || placeholder.test(address + recipient))
            return {error: '订单缺少收货地址，请先在淘宝设置默认收货地址'};
        const hasPhoneLine = lines.some(line => !/实付|应付|需付款|合计|运费|商品|订单号|数量/.test(line) &&
            /(?:1\d{2}\*{4}\d{4}|1[3-9]\d{9}|\d[\d *-]{3,}\d)/.test(line));
        const hasAddress = Boolean(address) || Boolean(recipient && /\d[\d *-]{3,}\d/.test(recipient)) ||
            (/收货地址|默认地址|寄送至/.test(text) && hasPhoneLine);
        if (!hasAddress)
            return {error: '订单缺少收货地址，请先在淘宝设置默认收货地址'};
        const compactLines = lines.map(compact).filter(Boolean);
        const shippingValOnly = /^(?:包邮|免运费|免邮|快递包邮|快递免邮|[￥¥]\d+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?元)$/;
        const mergedShipping = [];
        for (let i = 0; i < compactLines.length; i++) {
            if (/^运费[：:]?$/.test(compactLines[i]) && i + 1 < compactLines.length &&
                shippingValOnly.test(compactLines[i + 1])) {
                mergedShipping.push(compactLines[i] + compactLines[i + 1]);
                i++;
            } else {
                mergedShipping.push(compactLines[i]);
            }
        }
        const shipping = mergedShipping.filter(line => /运费|包邮|免邮/.test(line) &&
            !/实付|应付|需付款|支付金额|运费险/.test(line));
        if (!shipping.length || shipping.some(line =>
            !/^(?:(?:普通配送)?(?:快递)?(?:包邮|免运费|免邮)|运费[：:]?(?:包邮|免运费|免邮|[￥¥]\d+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?元))$/.test(line)) ||
            /待计算|计算中|加载中|到付|定金|尾款/.test(text))
            return {error: '无法确认含运费的最终实付款'};
        const totalLabelOnly = /^(?:实付款?|应付(?:金额|款)?|实付金额|需付款|支付金额)(?:[（(][^）)]{1,12}[）)])?[：:]?$/;
        const currencyOnly = /^[¥￥]\d+(?:\.\d{1,2})?$/;
        const numberOnly = /^\d+(?:\.\d{1,2})?$/;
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
        if (totals.length !== 1) return {error: '最终实付款缺失或有歧义'};
        const amount = totals[0].match(/^(?:实付款?|应付(?:金额|款)?|实付金额|需付款|支付金额)(?:[（(][^）)]{1,12}[）)])?[：:]?[¥￥](\d+(?:\.\d{1,2})?)$/);
        if (!amount) return {error: '最终实付款格式异常'};
        return {items, address, recipient, shipping, total: amount[1]};
    }

    function inspect(allowPresaleDisabled = false) {
        if (status() !== (cart ? 'cart' : 'review')) return {error: '页面状态发生变化，请检查登录、库存和验证提示'};
        const raw = cart ? readCart() : readOrder();
        if (raw.error) return raw;
        const rows = raw.rows || [];
        const data = cart ? {items: raw.items} : raw;
        const keys = data.items.map(item => item.id + '/' + item.sku);
        if (new Set(keys).size !== keys.length) return {error: cart ? 'duplicate' : '同一 SKU 存在重复商品行'};
        data.items.sort((a, b) => (a.id + '/' + a.sku).localeCompare(b.id + '/' + b.sku));
        const found = cart ? locateCartCheckout(rows) : locateSubmitButton();
        const checkoutInfo = {
            state: found.state,
            source: found.source,
            count: found.count,
            reason: found.reason,
            iframes: found.iframes || 0,
            shadows: found.shadows || 0,
            cashierBlocked: Boolean(found.cashierBlocked),
        };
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
        if (submitter && (event.submitter === submitter || !event.submitter)) {
            submitter = null;
            allowFormSubmitUntil = 0;
            return;
        }
        if (used && allowFormSubmitUntil && Date.now() <= allowFormSubmitUntil) {
            allowFormSubmitUntil = 0;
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

    // Python 只向本任务的当前文档签发一次很短的点击许可。滚动、悬浮或鼠标按下
    // 都可能改变价格，故在官网收到 click 之前还要对照整份快照。
    window.secKillScheduled = (token, expected, ttl, allowPresaleDisabled = false) => {
        if (token !== key || used) return null;
        const view = inspect(!expected && Boolean(allowPresaleDisabled));
        if (view.error) return expected ? null : view;
        if (!expected) {
            // 只有完整核对成功后才锁定选择，读取失败时允许本人重新勾选。
            if (cart) frozen = true;
            return cart ? {items: view.data.items, checkout: view.checkout} : view.data;
        }
        if (!view.data || !view.button || view.checkout?.state !== 'ready' ||
            pending || JSON.stringify(view.data) !== JSON.stringify(expected)) return null;
        attachWindow(view.button.ownerDocument?.defaultView);
        pending = {button: view.button, data: JSON.stringify(expected), start: Date.now(), ttl};
        return view.button;
    };
})
