// 只读官网显示的商品行、订单汇总和收货信息。无法唯一识别时拒绝操作。
(({visible, disabled, compact, checkout, submit, boxes, controls, rowFor, itemFor, status}, key) => {
    const cart = location.host === 'cart.taobao.com';
    const choices = new WeakMap();
    const buttons = 'button, a, [role=button], #J_Go, #submitOrder, input[type=submit], ' +
        '[class*="submitBtn" i], [class*="submitOrder" i], [class*="checkoutBtn" i], .go-btn';
    const product = 'a[href*="item.taobao.com"], a[href*="detail.tmall.com"]';
    const specs = '[class*="sku" i], [class*="prop" i], [class*="spec" i]';
    const quantities = 'input[type=number], input[class*="amount" i], input[class*="quantity" i], ' +
        '[class*="quantity" i], [class*="itemAmount" i], [class*="item-amount" i]';
    const label = el => compact(el.innerText || el.value || '');
    const shown = (root, selector) => [...root.querySelectorAll(selector)].filter(visible);
    const clean = text => text.trim().replace(/\s+/g, ' ');
    let pending = null;
    let frozen = false;
    let selectionChanged = false;
    let submitter = null;
    let used = false;

    function unique(values) {
        const set = new Set(values);
        return set.size === 1 ? values[0] : null;
    }

    function links(row) {
        return shown(row, product).filter(el => el.protocol === 'https:' &&
            ['item.taobao.com', 'detail.tmall.com'].includes(el.host));
    }

    function readItem(row) {
        const anchors = links(row);
        const params = anchors.map(a => new URL(a.href).searchParams);
        const id = unique(params.flatMap(p => p.getAll('id')));
        const sku = unique([
            ...params.flatMap(p => [...p.getAll('skuId'), ...p.getAll('sku_id'), ...p.getAll('skuid')]),
            ...[row, ...shown(row, '[data-sku-id], [data-skuid]')].flatMap(el => [el.dataset.skuId, el.dataset.skuid])
        ].filter(v => v != null));
        const title = unique(anchors.map(a => clean(a.innerText)).filter(Boolean));
        const variants = shown(row, specs).filter(el => !row.contains(el.parentElement.closest(specs)));
        const variant = variants.map(el => clean(el.innerText)).filter(Boolean).join(' ');
        const amounts = shown(row, quantities).filter(el => !shown(el, quantities).length);
        const qty = amounts.length === 1 && compact(amounts[0].value || amounts[0].innerText)
            .replace(/^(?:数量[：:]?|[×xX])/, '');
        if (!/^[1-9]\d*$/.test(id) || !/^[1-9]\d*$/.test(sku) || !title ||
            !variant || !/^[1-9]\d*$/.test(qty) || !Number.isSafeInteger(Number(qty))) return null;
        if (amounts[0].matches('input') && !amounts[0].validity.valid) return null;
        return {id, sku, title, variant, quantity: Number(qty)};
    }

    function readCart() {
        if (selectionChanged) return {error: 'changed'};
        const items = [];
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
            const item = readItem(row);
            if (!item) return {error: 'item'};
            if (choices.get(box) !== JSON.stringify([current.key, item]))
                return {error: 'reselect'};
            items.push(item);
        }
        if (!items.length) return {error: 'unselected'};
        const counts = [...compact(document.body.innerText).matchAll(
            /已选(?:择)?(?:商品)?[：:]?(\d+)(?:件|个)|结算[（(](\d+)[）)]/g
        )].map(m => Number(m[1] || m[2]));
        if (!counts.length || counts.some(n => n !== items.length)) return {error: 'count'};
        return {items};
    }

    // 限定到最小的完整商品行，同一行的图片和标题可能各有一个链接。
    function readOrder() {
        const rows = new Set();
        for (const link of links(document)) {
            let row = link.parentElement;
            while (row && row !== document.body &&
                   !(shown(row, specs).length && shown(row, quantities).length)) row = row.parentElement;
            if (!row || row === document.body) return {error: '订单中存在无法核对的商品'};
            rows.add(row);
        }
        const items = [...rows].map(readItem);
        if (!items.length || items.includes(null)) return {error: '订单商品 ID、SKU、规格或数量不明确'};
        const text = compact(document.body.innerText);
        const counts = [...text.matchAll(/共(?:计)?(\d+)件(?:商品|宝贝)?/g)];
        if (counts.length !== 1 || Number(counts[0][1]) !== items.reduce((sum, item) => sum + item.quantity, 0))
            return {error: '订单商品总件数缺失或不一致'};

        const lines = document.body.innerText.split('\n').map(clean);
        const field = re => {
            const hits = lines.filter(line => re.test(line));
            return hits.length === 1 ? hits[0].replace(re, '').trim() : '';
        };
        const address = field(/^(?:寄送至|收货地址)\s*[：:]\s*/);
        const recipient = field(/^收货人\s*[：:]\s*/);
        if (!address || !/\d[\d *-]{3,}\d/.test(recipient) || /请选择|待填写|请填写|新增地址/.test(address + recipient))
            return {error: '收货地址或收货人不明确'};
        const shipping = lines.map(compact).filter(line => /运费|包邮/.test(line));
        if (!shipping.length || shipping.some(line =>
            !/^(?:包邮|免运费|运费[：:]?(?:包邮|免运费|[￥¥]\d+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?元))$/.test(line)) ||
            /待计算|计算中|加载中|到付|定金|尾款/.test(text))
            return {error: '无法确认含运费的最终实付款'};
        const totals = lines.map(compact).filter(line => /实付|应付金额|需付款|应付款|支付金额/.test(line));
        if (totals.length !== 1) return {error: '最终实付款缺失或有歧义'};
        const amount = totals[0].match(/^(?:实付款|应付金额|实付金额|需付款|应付款)[：:]?[¥￥](\d+(?:\.\d{1,2})?)$/);
        if (!amount) return {error: '最终实付款格式异常'};
        return {items, address, recipient, shipping, total: amount[1]};
    }

    function inspect() {
        if (status() !== (cart ? 'cart' : 'review')) return {error: '页面状态发生变化，请检查登录、库存和验证提示'};
        const data = cart ? readCart() : readOrder();
        if (data.error) return data;
        const expected = cart ? checkout : /^(?:确认)?提交订单$/;
        const candidates = shown(document, buttons).filter(el =>
            expected.test(label(el)) && !shown(el, buttons).length);
        if (candidates.length !== 1 || disabled(candidates[0]))
            return {error: cart ? 'checkout' : '提交按钮缺失、不可用或有歧义'};
        const keys = data.items.map(item => item.id + '/' + item.sku);
        if (new Set(keys).size !== keys.length) return {error: cart ? 'duplicate' : '同一 SKU 存在重复商品行'};
        data.items.sort((a, b) => (a.id + '/' + a.sku).localeCompare(b.id + '/' + b.sku));
        return {data, button: candidates[0]};
    }

    // Python 只向本任务的当前文档签发一次很短的点击许可。滚动、悬浮或鼠标按下
    // 都可能改变价格，故在官网收到 click 之前还要对照整份快照。
    window.secKillScheduled = (token, expected, ttl) => {
        if (token !== key || used) return null;
        const view = inspect();
        if (view.error) return expected ? null : {error: view.error};
        if (!expected) {
            // 只有完整核对成功后才锁定选择，读取失败时允许本人重新勾选。
            if (cart) frozen = true;
            return view.data;
        }
        if (!view.data || pending || JSON.stringify(view.data) !== JSON.stringify(expected)) return null;
        pending = {button: view.button, data: JSON.stringify(expected), start: Date.now(), ttl};
        return view.button;
    };

    window.addEventListener('click', event => {
        const box = event.target.closest(boxes);
        if (cart && box && event.isTrusted && !pending && !used) {
            if (frozen) selectionChanged = true;
            const selecting = box.matches('input') ? box.checked : box.getAttribute('aria-checked') === 'false';
            const current = itemFor(box);
            if (selecting && current && !current.unavailable)
                choices.set(box, JSON.stringify([current.key, readItem(rowFor(box))]));
            else choices.delete(box);
            return;
        }
        const button = event.target.closest(buttons) || event.target;
        if (!pending && !checkout.test(label(button)) && !submit.test(label(button)) &&
            button.id !== 'submitOrder') return;
        const permit = pending;
        pending = null;
        let accepted = false;
        try {
            if (permit && event.isTrusted && event.detail === 1 && button === permit.button) {
                const view = inspect();
                const elapsed = Date.now() - permit.start;
                accepted = elapsed >= 0 && elapsed < permit.ttl && view.button === button &&
                    JSON.stringify(view.data) === permit.data;
                if (accepted) {
                    used = true;
                    submitter = button;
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
    }, true);
    window.addEventListener('submit', event => {
        if (submitter && event.submitter === submitter) {
            submitter = null;
            return;
        }
        event.preventDefault();
        event.stopImmediatePropagation();
    }, true);
})
