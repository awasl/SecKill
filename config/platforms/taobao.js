// 两种模式共用页面识别，每个浏览器上下文只安装一套点击处理器。
(installScheduled => {
    if (window !== top || location.protocol !== 'https:' ||
        !['cart.taobao.com', 'buy.taobao.com', 'buy.tmall.com',
          'trade.taobao.com', 'trade.tmall.com', 'buyertrade.taobao.com'].includes(location.host)) return;

    const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible' &&
        !el.closest('[hidden], [aria-hidden=true]') && getComputedStyle(el).opacity !== '0';
    const disabled = el => el.closest(':disabled, [aria-disabled="true"], [class*="disabled" i]');
    const compact = text => text.replace(/\s/g, '');
    const checkout = /^(?:去)?结算(?:[（(]\d+[）)])?$/;
    const submit = /^(?:提交订单|确认提交订单|确认提交)$/;
    const receipt = /^(?:订单提交成功|下单成功|订单创建成功)[！!。]?(?:订单(?:编号|号)[：:]?\d{8,})?$/;
    const orderNumber = /订单(?:编号|号)[：:]?\d{8,}/;
    const total = /(?:(?:实付款|应付金额|实付金额|需付款)[：:]?[¥￥]?|合计[：:]?[¥￥])\d[\d,]*(?:\.\d+)?/g;
    const unavailable = /售罄|售完|库存不足|库存为?0件|无货|缺货|已下架|已失效|无法购买|不可购买|无法配送|暂不支持配送|超出限购/;
    const boxes = 'input[type=checkbox], [role=checkbox]';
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

    function status() {
        if (!document.body) return 'loading';
        const text = compact(document.body.innerText);
        if (/安全验证|滑块验证|请完成验证|访问受限|访问过于频繁|验证码|操作频繁|风控|请稍后再试/.test(text) ||
            [...document.querySelectorAll('iframe[src*="captcha"],iframe[src*="punish"],#nocaptcha')].some(visible))
            return 'challenge';
        if (/请(?:先|重新)?登[录陆]|未登录|扫码登录|密码登录|登录已?(?:失效|过期|超时)/.test(text) ||
            [...document.querySelectorAll('iframe[src*="login.taobao.com"],input[type=password]')].some(visible))
            return 'login';
        if (phase === 'result' && /订单提交失败|下单失败|订单创建失败/.test(text)) return 'failed';
        if (orderNumber.test(text)) {
            // 只认本次提交之后出现的回执，不从帮助文案或历史列表推断成功。
            const confirmation = document.body.innerText.split('\n').some(line => receipt.test(compact(line)));
            if (phase === 'result' && confirmation && location.host !== 'cart.taobao.com' &&
                !/历史订单|订单列表|全部订单/.test(text)) return 'receipt';
            return 'unknown';
        }
        if (location.host === 'cart.taobao.com') {
            if (checkedOut && !text.includes('提交订单')) return 'loading';
            if (/购物车(?:里|内)?(?:还是|是|为)?空(?:空如也|的)?|购物车暂无商品/.test(text)) return 'empty';
            if (!checkedOut) {
                const items = controls(document).map(itemFor).filter(Boolean);
                if (items.length && items.every(item => item.unavailable)) return 'stock';
                if (items.length && text.includes('结算')) return 'cart';
                return 'unknown';
            }
        }
        if (unavailable.test(text)) return 'stock';
        const amount = text.match(total)?.join('|');
        if (!amount || !/确认订单|核对订单|确认收货地址/.test(text) ||
            !/商品信息|商品明细|商品清单|数量|规格/.test(text) ||
            !/提交订单|确认提交/.test(text)) return 'unknown';
        if (!reviewedAmount) reviewedAmount = amount;
        return reviewedAmount === amount ? 'review' : 'changed';
    }

    window.secKillStatus = current => {
        phase = current;
        const state = status();
        if (current === 'start' && state === 'cart') phase = 'cart';
        if (current === 'checkout' && state === 'review') phase = 'review';
        return state;
    };

    if (installScheduled) {
        installScheduled({visible, disabled, compact, checkout, submit, boxes,
                          controls, rowFor, itemFor, status});
        return;
    }

    window.addEventListener('click', event => {
        const target = event.target;
        const box = target.closest(boxes);
        if (phase === 'cart' && box && event.isTrusted) {
            // 原生输入在 click 前改变 checked，自定义控件由站点处理 click 后更新。
            const selecting = box.matches('input') ? box.checked : box.getAttribute('aria-checked') === 'false';
            const item = itemFor(box);
            if (selecting && item && !item.unavailable) choices.set(box, item.key);
            else choices.delete(box);
            return;
        }
        const button = target.closest('button, a, [role=button], #submitOrder, input[type=submit]') || target;
        const label = compact(button.innerText || button.value || '');
        let error;
        let action;
        if (checkout.test(label) && location.host === 'cart.taobao.com') {
            action = 'checkout';
            if (checkedOut || phase !== 'cart' || status() !== 'cart') error = 'invalid';
            else error = selectionError();
        } else if (submit.test(label) || button.id === 'submitOrder') {
            action = 'submit';
            const state = status();
            if (state === 'changed') {
                reviewedAmount = '';
                error = 'changed';
            } else if (submitted || !submit.test(label) || phase !== 'review' || state !== 'review') {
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
