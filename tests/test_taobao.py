"""淘宝离线回归。全新上下文断网，路由只返回合成页面，手势仅作用于夹具。"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from playwright.sync_api import sync_playwright

from main import build_parser
from seckill.adapters.registry import detect, load_adapters
from seckill.adapters.taobao_scheduled import ScheduledCheckout
from seckill.cli import run_cli
from seckill.core.clock import Clock
from seckill.core.events import EventBus, EventKind
from seckill.core.models import BEIJING, SeckillTask, TaskStatus, parse_limit
from seckill.core.scheduler import SeckillScheduler
from seckill.utils.paths import resource_dir

CART = "https://cart.taobao.com/cart.htm"
ORDER = "https://buy.taobao.com/order/confirm_order.htm"
LOGIN = "https://login.taobao.com/havanaone/login/login.htm"
FIXTURE = Path(__file__).parent / "fixtures/taobao_cart.html"
REVIEW = """<!doctype html><meta charset=utf-8>
<h1>确认订单</h1><p>模拟商品 规格 B 数量 1</p><p>实付款 ￥19.90</p>
<button id="submitOrder">提交订单</button>
<button onclick="recordAction('pay')">立即支付</button>
<section></section>
<script>
document.querySelector('#submitOrder').onclick = () => {
    recordAction('submit');
    document.querySelector('section').innerText = window.result || '';
};
</script>"""
RECEIPT = "订单提交成功 订单号：1234567890"


class EntryTest(unittest.TestCase):
    def setUp(self):
        self.bus = EventBus()
        self.adapters = load_adapters(resource_dir() / "config/platforms", self.bus)

    def test_hosts(self):
        for url in (CART, CART + "?ref=item.jd.com", "https://detail.tmall.com/item.htm?id=42"):
            self.assertEqual(detect(self.adapters, url), "taobao")
        for url in ("https://cart.taobao.com.invalid/", "https://example.org/?r=" + CART,
                    "http://cart.taobao.com/", "https://cart.taobao.com@example.org/"):
            self.assertEqual(detect(self.adapters, url), "")
        self.assertEqual(detect(self.adapters, "https://item.jd.com/12.html"), "jd")

    @patch("seckill.cli.signal.signal")
    @patch("seckill.cli.SessionManager")
    @patch("seckill.cli.SeckillScheduler")
    def test_cli(self, scheduler, session, signal):
        def cli(*options):
            args = build_parser().parse_args(["--cli", "--platform", "taobao", *options])
            return run_cli(args, self.adapters, self.bus, Mock())

        for opts in (("--headless",), ("--qty", "2"), ("--timeout", "0"), ("--url", "https://example.org/")):
            self.assertEqual(cli(*opts), 2)
        scheduler.assert_not_called()
        scheduler.return_value.is_alive.return_value = False
        scheduler.return_value.status = TaskStatus.FAILED
        self.assertEqual(cli(), 1)
        self.assertEqual(scheduler.call_args.kwargs["task"].url, CART)
        scheduler.return_value.status = TaskStatus.SUCCEEDED
        self.assertEqual(cli(), 0)

    def test_limit_in_exact_cents(self):
        self.assertEqual(parse_limit("0.01"), 1)
        self.assertEqual(parse_limit("999.9"), 99990)
        for value in ("", "-1", "0.00", "1e3", "NaN", "10.000", "9.99元", "2,000"):
            with self.assertRaises(ValueError, msg=value):
                parse_limit(value)

    @patch("seckill.cli.signal.signal")
    @patch("seckill.cli.SessionManager")
    @patch("seckill.cli.SeckillScheduler")
    def test_scheduled_cli(self, scheduler, session, signal):
        def cli(*options):
            args = build_parser().parse_args(["--cli", "--platform", "taobao", *options])
            return run_cli(args, self.adapters, self.bus, SimulatedClock())

        opts = ("--time", "2026-12-28 20:00:00", "--max-total", "9.95")
        for invalid in (("--dry-run",), ("--auto-submit", "--max-total", "9.95"),
                        ("--auto-submit", "--time", opts[1]), opts,
                        ("--time", "2026-12-28 19:59:40", "--dry-run", "--max-total", "1"),
                        ("--auto-submit", *opts, "--url", "https://item.taobao.com/item.htm?id=18")):
            self.assertEqual(cli(*invalid), 2)
        scheduler.assert_not_called()
        scheduler.return_value.is_alive.return_value = False
        scheduler.return_value.status = TaskStatus.REHEARSED
        self.assertEqual(cli("--dry-run", *opts), 0)
        task = scheduler.call_args.kwargs["task"]
        self.assertEqual(task.taobao_mode, "dry-run")
        self.assertEqual(task.limit_cents, 995)
        self.assertEqual(task.target_time, datetime(2026, 12, 28, 20, tzinfo=BEIJING))
        self.assertFalse(task.prefer_api)
        self.assertEqual(task.max_attempts, 1)
        scheduler.return_value.status = TaskStatus.CANCELLED
        self.assertEqual(cli("--auto-submit", *opts), 130)
        self.assertEqual(scheduler.call_args.kwargs["task"].taobao_mode, "auto")


class CartFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.context = self.browser.new_context(offline=True, service_workers="block")
        self.addCleanup(self.context.close)
        self.context.set_default_timeout(2000)
        self.routes = {CART: FIXTURE.read_text(encoding="utf-8"), ORDER: REVIEW}
        self.context.route("**/*", self._serve)
        self.actions = []
        self.context.expose_function("recordAction", lambda *args: self.actions.append(args))
        self.page = self.context.new_page()
        self.bus = EventBus()
        self.events = []
        self.bus.subscribe(self.events.append)
        self.adapter = load_adapters(resource_dir() / "config/platforms", self.bus)["taobao"]
        self.task = SeckillTask("taobao", CART, timeout_seconds=5)

    def _serve(self, route):
        if route.request.url in self.routes:
            route.fulfill(content_type="text/html; charset=utf-8", body=self.routes[route.request.url])
        else:
            route.abort()

    def messages(self):
        return "\n".join(event.message for event in self.events)

    def drive(self, *steps):
        """用调度器真实入口，按提示执行测试用户手势。测试不启动持久化浏览器。"""
        pending = list(steps)
        session = Mock(page=self.page)
        self.browser_session = session
        scheduler = SeckillScheduler(self.task, self.adapter, SimpleNamespace(dir=None), self.bus,
                                     getattr(self, "clock", Clock()))
        self.scheduler = scheduler
        errors = []
        auto_stop_handoff = getattr(self, "_auto_stop_handoff", False) and not any(
            "保留浏览器" in marker for marker, _ in pending
        )

        def user(event):
            if pending and pending[0][0] in event.message:
                _, step = pending.pop(0)
                try:
                    step(self.context.pages[-1])
                except Exception as exc:
                    errors.append(exc)
                    scheduler.stop()
            elif auto_stop_handoff and "保留浏览器" in event.message:
                scheduler.stop()

        self.bus.subscribe(user)
        with patch("seckill.core.scheduler.BrowserSession", return_value=session) as browser:
            scheduler.run()
        if errors:
            raise errors[0]
        browser.assert_called_once_with(profile_dir=None, standard=True)
        session.screenshot.assert_not_called()
        session.cookies.assert_not_called()
        session.close.assert_called_once()
        self.assertFalse(pending, self.messages())
        self.assertNotIn("规格 B", self.messages())
        self.assertNotIn("1234567890", self.messages())
        self.assertNotIn("测试街", self.messages())
        return scheduler.status


class CartTest(CartFixture):
    @staticmethod
    def select(page):
        page.check("#second")
        page.click("#checkout")

    @staticmethod
    def submit(page):
        page.evaluate("(value) => window.result = value", RECEIPT)
        page.dblclick("#submitOrder")

    def test_preselection_select_all_changed_spec_and_unavailable(self):
        def choose(page):
            page.click("#checkout")
            page.evaluate("document.querySelector('#first').checked = true; update()")
            page.click("#checkout")
            page.uncheck("#first")
            page.check("#all")
            page.click("#checkout")
            page.uncheck("#all")
            page.check("#first")
            page.locator("main span").first.evaluate("el => el.innerText = '规格 C'")
            page.click("#checkout")
            page.locator("main span").first.evaluate("el => el.innerText = '库存不足'")
            page.click("#checkout")
            page.uncheck("#first")
            self.assertFalse(self.actions)
            self.select(page)

        status = self.drive(("逐行勾选后", choose), ("收货地址", self.submit))
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, [("checkout", [False, True]), ("submit",)])
        self.assertIn("已拦截结算", self.messages())
        self.assertIn("库存不足", self.messages())

    def test_login_then_popup_checkout(self):
        self.task.url = "https://item.taobao.com/item.htm?id=18"
        self.routes[self.task.url] = '<a href="' + LOGIN + '">登录</a>'
        self.routes[LOGIN] = '<a href="' + CART + '">登录完成</a>'

        def choose(page):
            page.evaluate("window.popup = true")
            self.select(page)

        status = self.drive(("加购", lambda page: page.click("a")),
                            ("登录或扫码", lambda page: page.click("a")),
                            ("逐行勾选后", choose), ("收货地址", self.submit))
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, [("checkout", [False, True]), ("submit",)])

    def test_login_expired_at_checkout(self):
        self.routes[ORDER] = "<p>亲，请登录</p>" + REVIEW
        self.assertEqual(self.drive(("逐行勾选后", self.select)), TaskStatus.FAILED)
        self.assertIn("登录已失效", self.messages())
        self.assertEqual(len(self.actions), 1)

    def test_missing_amount_blocks_submission(self):
        self.routes[ORDER] = REVIEW.replace("实付款 ￥19.90", "")
        self.task.timeout_seconds = 1
        self.assertEqual(self.drive(("逐行勾选后", self.select)), TaskStatus.FAILED)
        self.page.click("#submitOrder")
        self.assertEqual(len(self.actions), 1)
        self.assertIn("超时", self.messages())

    def test_cashier_is_not_proof(self):
        self.task.timeout_seconds = 2
        cashier = "https://cashier.alipay.com/pay"
        self.routes[cashier] = RECEIPT
        self.routes[ORDER] = REVIEW.replace(
            "recordAction('submit');", f"recordAction('submit'); location.href = '{cashier}';"
        )

        status = self.drive(("逐行勾选后", self.select), ("收货地址", lambda p: p.click("#submitOrder")))
        self.assertEqual(status, TaskStatus.FAILED)
        self.assertIn("收银台", self.messages())
        self.assertIn("未确认", self.messages())
        self.assertEqual(self.actions, [("checkout", [False, True]), ("submit",)])

    def test_quantity_change_or_offscreen_selection(self):
        self.routes[ORDER] = REVIEW.replace("数量 1", "数量 2").replace("19.90", "39.80")

        def choose(page):
            page.check("#second")
            page.locator("input[type=number]").last.fill("2")
            page.click("#checkout")
            page.uncheck("#second")
            page.check("#second")
            page.locator("output").evaluate("el => el.textContent = '已选商品 2 件'")
            page.click("#checkout")
            self.assertFalse(self.actions)
            page.evaluate("update()")
            page.click("#checkout")

        status = self.drive(("逐行勾选后", choose), ("收货地址", self.submit))
        self.assertEqual(status, TaskStatus.SUCCEEDED)
        self.assertEqual(self.actions, [("checkout", [False, True]), ("submit",)])

    def test_order_rejected_and_double_click(self):
        def rejected(page):
            page.evaluate("window.result = '下单失败'")
            page.dblclick("#submitOrder")

        status = self.drive(("逐行勾选后", self.select), ("收货地址", rejected))
        self.assertEqual(status, TaskStatus.FAILED)
        self.assertIn("页面提示异常", self.messages())
        self.assertEqual(self.actions, [("checkout", [False, True]), ("submit",)])

    def test_price_change_requires_new_confirmation(self):
        def review(page):
            page.locator("p").last.evaluate("el => el.innerText = '实付款 ￥21.00'")
            page.dblclick("#submitOrder")
            self.assertEqual(self.actions, [("checkout", [False, True])])
            self.submit(page)

        status = self.drive(("逐行勾选后", self.select), ("收货地址", review))
        self.assertIn("已拦截提交", self.messages())
        self.assertEqual(status, TaskStatus.SUCCEEDED)
        self.assertEqual(self.actions, [("checkout", [False, True]), ("submit",)])

    def test_help_or_history_is_not_a_receipt(self):
        self.task.timeout_seconds = 2

        def history(page):
            page.evaluate("window.result = '帮助：下单成功后如何修改订单号？\\n历史订单\\n订单号：1234567890'")
            page.click("#submitOrder")

        status = self.drive(("逐行勾选后", self.select), ("收货地址", history))
        self.assertEqual(status, TaskStatus.FAILED)
        self.assertIn("下单结果未确认", self.messages())

    def test_unknown_layout(self):
        self.task.timeout_seconds = 1
        self.routes[CART] = "<p>购物车</p><button>结算</button>"
        self.assertEqual(self.drive(), TaskStatus.FAILED)
        self.assertIn("页面结构变化", self.messages())
        self.assertFalse(self.actions)

    def test_unconfirmed_submission_never_retries(self):
        self.task.timeout_seconds = 2

        def ambiguous(page):
            page.evaluate("window.result = '订单提交成功'")
            page.dblclick("#submitOrder")

        status = self.drive(("逐行勾选后", self.select), ("收货地址", ambiguous))
        self.assertEqual(status, TaskStatus.FAILED)
        self.assertIn("勿重复提交", self.messages())
        self.assertEqual(self.actions, [("checkout", [False, True]), ("submit",)])

    def test_review_without_confirmation(self):
        self.task.timeout_seconds = 2
        self.assertEqual(self.drive(("逐行勾选后", self.select)), TaskStatus.FAILED)
        self.assertIn("收货地址", self.messages())
        self.assertEqual(self.actions, [("checkout", [False, True])])

    def test_empty(self):
        self.routes[CART] = "<p>购物车为空</p>"
        self.assertEqual(self.drive(), TaskStatus.FAILED)
        self.assertIn("购物车为空", self.messages())
        self.assertFalse(self.actions)

    def test_sold_out(self):
        self.routes[CART] = self.routes[CART].replace("模拟商品", "已售罄")
        self.assertEqual(self.drive(), TaskStatus.FAILED)
        self.assertIn("库存不足", self.messages())
        self.assertFalse(self.actions)

    def test_challenge(self):
        self.routes[CART] = "<p>请完成验证</p>" + self.routes[CART]
        self.task.timeout_seconds = 1
        self.assertEqual(self.drive(), TaskStatus.FAILED)
        self.assertIn("安全验证", self.messages())
        self.assertNotIn(EventKind.SESSION, [event.kind for event in self.events])
        self.assertFalse(self.actions)

    def test_manual_new_cart_div_btn_coupon_checkout(self):
        self.routes[CART] = self.routes[CART].replace(
            '<button id="checkout">结算</button>',
            '<div id="checkout" class="btn--Q3S8InIj"><span>领券结算</span></div>'
        )

        def choose(page):
            page.click("#checkout")
            self.assertFalse(self.actions)
            page.check("#second")
            page.click("#checkout span")

        status = self.drive(("逐行勾选后", choose), ("收货地址", self.submit))
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, [("checkout", [False, True]), ("submit",)])
        self.assertIn("已拦截结算", self.messages())


class SimulatedClock:
    def __init__(self):
        self.elapsed = 0
        self.jump = 0
        self.start = datetime(2026, 12, 28, 19, 59, 40, tzinfo=BEIJING)

    def seconds_until(self, target):
        return (target - self.start).total_seconds() - self.elapsed - self.jump

    def pause(self, seconds):
        self.elapsed += seconds


class ScheduledCartTest(CartFixture):
    _auto_stop_handoff = True

    def setUp(self):
        super().setUp()
        self.clock = SimulatedClock()
        self.task.taobao_mode = "auto"
        self.task.limit_cents = 1990
        self.task.target_time = self.clock.start + timedelta(seconds=20)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.enterContext(patch("seckill.adapters.taobao_scheduled.data_dir", return_value=self.home))
        self.enterContext(patch("seckill.adapters.taobao_scheduled.monotonic", lambda: self.clock.elapsed))
        self.enterContext(patch.object(ScheduledCheckout, "_pause", self.clock.pause))
        self.routes[CART] = self.routes[CART].replace(
            '<span>规格 A', '<span class="sku">规格 A'
        ).replace('<span>规格 B', '<span class="sku">规格 B').replace(
            'id=18"', 'id=18&skuId=21"', 1
        ).replace('id=18"', 'id=18&skuId=22"')
        self.routes[ORDER] = REVIEW.replace('<p>模拟商品 规格 B 数量 1</p>', """
            <article>
              <a href="https://item.taobao.com/item.htm?id=18&skuId=22">模拟商品</a>
              <span class="sku">规格 B</span><span class="quantity">数量 1</span>
            </article>
            <p>共 1 件商品</p><p>运费 ￥3.00</p>
            <p>寄送至：测试街 1 号</p><p>收货人：甲 1****2</p>
        """).replace("window.result || ''", "window.result || '" + RECEIPT + "'")
        self.checkout = [("checkout", [False, True])]
        self.submitted = self.checkout + [("submit",)]

    def select(self, panel):
        self.page.check("#second")
        panel.click("#read")

    def authorize(self, panel):
        summary = panel.inner_text("#summary")
        self.assertIn("19.90", summary)
        self.assertIn("北京时间 2026-12-28 20:00:00", summary)
        self.assertIn("SKU 22", summary)
        self.assertIn("规格 B", summary)
        panel.fill("#address", "测试街 1 号")
        panel.fill("#recipient", "甲 1****2")
        panel.click("#confirm")

    def scheduled(self, *later):
        return self.drive(("标签页读取商品", self.select), ("确认任务明细", self.authorize), *later)

    def test_auto_waits_beyond_prepare_timeout_and_submits_once(self):
        def at_target(panel):
            self.assertEqual(self.clock.elapsed, 20)
            self.assertFalse(self.actions)

        self.assertEqual(self.scheduled(("正在复核购物车", at_target)), TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, self.submitted)
        self.assertIn("保留浏览器", self.messages())
        self.assertIsNone(self.page.evaluate("() => window.secKillScheduled('any', {quickSubmit: true}, 1000)"))
        marker, = (self.home / "taobao-once").iterdir()
        self.assertEqual(marker.read_bytes(), b"")

    def test_dry_run(self):
        self.task.taobao_mode = "dry-run"
        self.assertEqual(self.scheduled(), TaskStatus.REHEARSED, self.messages())
        self.assertNotIn("保留浏览器", self.messages())
        self.page.click("#submitOrder")
        self.assertEqual(self.actions, self.checkout)
        self.assertFalse(list(self.home.iterdir()))

    def test_two_skus_quantity_and_popup(self):
        self.routes[CART] = self.routes[CART].replace("if (window.popup)", "if (true)")
        review = self.routes[ORDER]
        self.routes[ORDER] = review.replace("<article>", """
            <article>
              <a href="https://item.taobao.com/item.htm?id=18&skuId=21">模拟商品</a>
              <span class="sku">规格 A</span><span class="quantity">数量 2</span>
            </article><article>""").replace("共 1 件商品", "共 3 件商品")

        def choose(panel):
            self.page.locator("input[type=number]").first.fill("2")
            self.page.check("#first")
            self.select(panel)

        def confirm(panel):
            self.assertIn("规格 A × 2", panel.inner_text("#summary"))
            self.authorize(panel)

        status = self.drive(("标签页读取商品", choose), ("确认任务明细", confirm))
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, [("checkout", [True, True]), ("submit",)])

    def test_no_authorization_or_manual_checkout(self):
        def choose(panel):
            self.page.check("#second")
            self.page.click("#checkout")
            panel.click("#read")

        def skip(panel):
            panel.evaluate("get('confirm').click()")

        status = self.drive(("标签页读取商品", choose), ("确认任务明细", skip))
        self.assertEqual(status, TaskStatus.FAILED)
        self.assertIn("超时", self.messages())
        self.assertFalse(self.actions)

    def test_select_all_is_refused(self):
        def choose(panel):
            self.page.check("#all")
            panel.click("#read")

        self.assertEqual(self.drive(("标签页读取商品", choose)), TaskStatus.FAILED)
        self.assertFalse(self.actions)

    def test_preselected_is_refused(self):
        self.routes[CART] = self.routes[CART].replace('id="second"', 'id="second" checked')
        self.assertEqual(self.drive(("标签页读取商品", lambda p: p.click("#read"))), TaskStatus.FAILED)
        self.assertIn("未识别到本次逐行勾选", self.messages())
        self.assertNotIn("设置数量", self.messages())
        self.assertFalse(self.actions)

    def assert_retryable(self, panel, reason):
        self.assertEqual(self.context.pages, [self.page, panel])
        self.assertIn(reason, panel.inner_text("#hint"))
        self.assertTrue(panel.is_enabled("#read"))
        self.assertTrue(panel.is_hidden("#confirm"))
        self.assertEqual(panel.inner_text("#summary"), "")
        self.assertFalse(self.actions)

    def test_split_rows_keep_long_ids_and_separate_skus(self):
        product = "90071992547409931234"
        skus = ("90071992547409931235", "90071992547409931236")
        rows = []
        for name, sku, qty in zip(("first", "second"), skus, (2, 3)):
            rows.append(f"""
                <article class="skuItem" data-item-id="{product}" data-sku-id="{sku}">
                  <div><input id="{name}" type="checkbox">
                    <a href="https://detail.tmall.com/item.htm?itemId={product}">模拟商品</a>
                  </div>
                  <span class="skuText">规格 {name}</span>
                  <div class="item-amount"><button>−</button>
                    <input type="text" value="{qty}"><button>+</button></div>
                </article>""")
        before, rest = self.routes[CART].split("<main>")
        self.routes[CART] = before + "<main>" + "".join(rows) + "</main>" + rest.split("</main>")[1]

        def choose(panel):
            self.page.check("#first")
            self.select(panel)

        def verify(panel):
            summary = panel.inner_text("#summary")
            self.assertIn(f"商品 {product} · SKU {skus[0]}\n规格 first × 2", summary)
            self.assertIn(f"商品 {product} · SKU {skus[1]}\n规格 second × 3", summary)
            panel.click("#cancel")

        status = self.drive(("标签页读取商品", choose), ("确认任务明细", verify))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertNotIn(product, self.messages())
        self.assertFalse(self.actions)

    def test_named_fields_and_image_link_match_order(self):
        self.task.taobao_mode = "dry-run"
        self.routes[CART] = self.routes[CART].replace(
            'id=18&skuId=22">模拟商品</a>',
            'item_id=18&skuID=22"><img width="12" height="12"></a><span class="itemTitle">模拟商品</span>'
        ).replace('<span class="sku">规格 B', '<span aria-label="商品规格">规格 B').replace(
            '<input type="number" value="1">', '<input name="quantity" type="text" value="1">'
        )
        self.assertEqual(self.scheduled(), TaskStatus.REHEARSED, self.messages())
        self.assertEqual(self.actions, self.checkout)

    def test_quantity_stepper_uses_input_not_button_text(self):
        self.routes[CART] = self.routes[CART].replace(
            '<input type="number" value="1">',
            '<div class="quantity"><button>−</button><input value="3"><button>+</button></div>'
        )

        def verify(panel):
            self.assertIn("规格 B × 3", panel.inner_text("#summary"))
            panel.click("#cancel")

        status = self.drive(("标签页读取商品", self.select), ("确认任务明细", verify))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertFalse(self.actions)

    def assert_quantity_review(self, markup, quantity, choose=None):
        self.routes[CART] = self.routes[CART].replace('<input type="number" value="1">', markup)

        def verify(panel):
            self.assertIn(f"商品 18 · SKU 22\n规格 B × {quantity}", panel.inner_text("#summary"))
            panel.click("#cancel")

        status = self.drive(("标签页读取商品", choose or self.select), ("确认任务明细", verify))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertFalse(self.actions)
        self.assertFalse(list(self.home.iterdir()))

    def test_fixed_one_disabled_and_promotion_rerender(self):
        def choose(panel):
            self.page.check("#second")
            self.page.evaluate("""() => {
                const box = document.querySelector('#second');
                box.parentElement.append('优惠已生效');
                box.replaceWith(box.cloneNode(true));
            }""")
            panel.click("#read")

        self.assert_quantity_review("""
            <div class="quantity"><button disabled>−</button>
              <input disabled value="1" max="1"><button disabled>+</button>
              <span class="quantityLimit">限购1件</span></div>
        """, 1, choose)

    def test_fixed_one_readonly_without_edit(self):
        self.assert_quantity_review('<input type="number" readonly value="1" max="1">限购一件', 1)

    def test_fixed_one_static_stepper(self):
        self.assert_quantity_review(
            '<div class="quantity"><button disabled>−</button><span>1</span><button disabled>+</button></div>', 1
        )

    def test_fixed_one_labeled_text(self):
        self.assert_quantity_review('<span>购买数量：1 件</span><span>限购1件</span>', 1)

    def test_fixed_one_checked_via_associated_label(self):
        self.routes[CART] = self.routes[CART].replace('id="second">', '''id="second">
            <label for="second" onclick="event.preventDefault(); this.control.checked = true; update()">
              <span>选择此行</span>
            </label>''')

        def choose(panel):
            self.page.click("label[for=second] span")
            panel.click("#read")

        self.assert_quantity_review('<span class="quantity">1</span>限购1件', 1, choose)

    def test_ordinary_quantity_before_check_and_row_text_change(self):
        def choose(panel):
            self.page.locator("input[type=number]").last.fill("3")
            self.page.check("#second")
            self.page.evaluate("document.querySelector('#second').parentElement.append('已享包邮')")
            panel.click("#read")

        self.assert_quantity_review('<input type="number" value="1" max="5">限购5件', 3, choose)

    def test_quantity_two_skus_fixed_and_editable(self):
        self.routes[CART] = self.routes[CART].replace(
            '<input type="number" value="1">', '<span>数量：1 件</span><span>限购1件</span>', 1
        )

        def choose(panel):
            self.page.locator("input[type=number]").fill("2")
            self.page.check("#first")
            self.select(panel)

        def verify(panel):
            summary = panel.inner_text("#summary")
            self.assertIn("SKU 21\n规格 A × 1", summary)
            self.assertIn("SKU 22\n规格 B × 2", summary)
            panel.click("#cancel")

        status = self.drive(("标签页读取商品", choose), ("确认任务明细", verify))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertFalse(self.actions)

    def test_quantity_limit_without_actual_value(self):
        self.routes[CART] = self.routes[CART].replace(
            '<input type="number" value="1">', '<span>限购<span class="quantity-limit">1</span>件</span>'
        )
        with patch("seckill.adapters.taobao_scheduled.logger.warning") as warning:
            self.assert_field_error("数量 缺失")
        warning.assert_called_once()
        reason = warning.call_args.args[1]
        self.assertIn("限购提示仅表示上限", reason)
        self.assertNotIn("模拟商品", reason)
        self.assertNotIn("SKU 22", reason)
        self.assertNotIn("规格 B", reason)

    def test_quantity_max_is_not_a_value(self):
        self.routes[CART] = self.routes[CART].replace(
            '<input type="number" value="1">', '<input type="number" disabled max="1">'
        )
        self.assert_field_error("数量 无效")

    def test_quantity_nested_limit_is_not_a_value(self):
        self.routes[CART] = self.routes[CART].replace(
            '<input type="number" value="1">', '<div><span>限购</span> <span class="quantity">1</span>件</div>'
        )
        self.assert_field_error("数量 无效")

    def test_quantity_readonly_over_max_rejected(self):
        self.routes[CART] = self.routes[CART].replace(
            '<input type="number" value="1">', '<input type="number" readonly value="2" max="1">'
        )
        self.assert_field_error("数量 无效")

    def test_quantity_static_and_input_disagree(self):
        self.routes[CART] = self.routes[CART].replace(
            '<input type="number" value="1">', '<input type="number" value="1"><span>数量：2</span>'
        )
        self.assert_field_error("数量 冲突")

    def test_quantity_changed_before_read_requires_reselection(self):
        def choose(panel):
            self.page.check("#second")
            self.page.locator("input[type=number]").last.fill("2")
            panel.click("#read")

        def retry(panel):
            self.assert_retryable(panel, "实际购买数量已变化")
            self.page.uncheck("#second")
            self.select(panel)

        def verify(panel):
            self.assertIn("SKU 22\n规格 B × 2", panel.inner_text("#summary"))
            panel.click("#cancel")

        status = self.drive(("标签页读取商品", choose), ("读取失败", retry), ("确认任务明细", verify))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertFalse(self.actions)

    def test_sku_changed_before_read_is_not_a_quantity_error(self):
        def choose(panel):
            self.page.check("#second")
            self.page.locator("main a").last.evaluate("a => a.href = a.href.replace('skuId=22','skuId=23')")
            panel.click("#read")

        def stop(panel):
            self.assert_retryable(panel, "商品、SKU、标题或规格已变化")
            self.assertNotIn("数量", panel.inner_text("#hint"))
            panel.click("#cancel")

        self.assertEqual(self.drive(("标签页读取商品", choose), ("读取失败", stop)), TaskStatus.CANCELLED)
        self.assertFalse(self.actions)

    def test_replaced_checkbox_after_authorization_is_rejected(self):
        def replace(panel):
            self.page.locator("#second").evaluate("box => box.replaceWith(box.cloneNode(true))")

        self.assertEqual(self.scheduled(("已授权", replace)), TaskStatus.FAILED)
        self.assertFalse(self.actions)

    def test_late_sku_requires_reselection_before_review(self):
        self.routes[CART] = self.routes[CART].replace("&skuId=22", "")

        def loaded(panel):
            self.assert_retryable(panel, "SKU 缺失")
            self.assertIn("商品 ID 正常", panel.inner_text("#hint"))
            self.assertIn("数量 正常", panel.inner_text("#hint"))
            self.page.evaluate("document.querySelector('#second').parentElement.dataset.skuid = '22'")
            panel.click("#read")

        def reselect(panel):
            self.assert_retryable(panel, "重新勾选")
            self.page.uncheck("#second")
            self.select(panel)

        def verify(panel):
            self.assertIn("SKU 22", panel.inner_text("#summary"))
            panel.click("#cancel")

        status = self.drive(("标签页读取商品", self.select), ("读取失败", loaded),
                            ("读取失败", reselect), ("确认任务明细", verify))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertFalse(self.actions)

    def assert_field_error(self, reason):
        def stop(panel):
            self.assert_retryable(panel, reason)
            self.assertNotIn("模拟商品", panel.inner_text("#hint"))
            self.assertNotIn("90071992547409931234", panel.inner_text("#hint"))
            panel.click("#cancel")

        status = self.drive(("标签页读取商品", self.select), ("读取失败", stop))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertNotIn("90071992547409931234", self.messages())
        self.assertFalse(self.actions)

    def test_conflicting_row_id_and_link_rejected(self):
        self.routes[CART] = self.routes[CART].replace(
            'id="second"', 'id="second" data-itemid="90071992547409931234"'
        )
        self.assert_field_error("商品 ID 冲突")

    def test_conflicting_sku_aliases_rejected(self):
        self.routes[CART] = self.routes[CART].replace("skuId=22", "skuId=22&sku_id=90071992547409931234")
        self.assert_field_error("SKU 冲突")

    def test_ambiguous_quantity_rejected(self):
        self.routes[CART] = self.routes[CART].replace(
            '<input type="number" value="1">', '<input type="number" value="1"><input name="quantity" value="2">'
        )
        self.assert_field_error("数量 冲突")

    def test_unselected_or_hidden_sku_is_not_a_source(self):
        self.routes[CART] = self.routes[CART].replace("&skuId=22", "").replace(
            '<span class="sku">规格 B', '<i hidden data-sku-id="22"></i><span class="sku">规格 B'
        )
        self.assert_field_error("SKU 缺失")

    def test_missing_variant_is_not_inferred_from_title(self):
        self.routes[CART] = self.routes[CART].replace('<span class="sku">规格 B</span>', "")
        self.assert_field_error("规格 缺失")

    def test_cart_link_uses_named_attributes_and_dimension_labels(self):
        self.routes[CART] = self.routes[CART].replace(
            'item.htm?id=18&skuId=22"', 'item.htm" data-item-id="18" data-skuid="22"'
        ).replace('<span class="sku">规格 B</span>',
                  '<span class="sku">颜色：蓝</span><span class="sku">尺码：大</span>')

        def verify(panel):
            self.assertIn("商品 18 · SKU 22\n颜色：蓝 尺码：大 × 1", panel.inner_text("#summary"))
            panel.click("#cancel")

        status = self.drive(("标签页读取商品", self.select), ("确认任务明细", verify))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertFalse(self.actions)

    def test_cart_link_tracking_parameter_is_not_item_id(self):
        self.routes[CART] = self.routes[CART].replace("id=18&skuId=22", "track_id=18&skuId=22")
        self.assert_field_error("商品 ID 缺失")

    def test_duplicate_spec_dimension_is_ambiguous(self):
        self.routes[CART] = self.routes[CART].replace(
            '<span class="sku">规格 B</span>',
            '<span class="sku">颜色：蓝</span><span class="sku">颜色：红</span>'
        )
        self.assert_field_error("规格 冲突")

    def test_invalid_quantity_is_not_rounded(self):
        self.routes[CART] = self.routes[CART].replace(
            '<input type="number" value="1">', '<input name="quantity" value="1.2">'
        )
        self.assert_field_error("数量 无效")

    def test_container_quantity_conflicts_with_input(self):
        self.routes[CART] = self.routes[CART].replace(
            '<input type="number" value="1">',
            '<div role="spinbutton" aria-valuenow="2"><input type="number" value="1"></div>'
        )
        self.assert_field_error("数量 冲突")

    def test_bad_diagnostic_cannot_echo_page_data(self):
        def choose(panel):
            self.page.evaluate("""() => {
                window.secKillScheduled = () => ({error: 'item',
                    fields: {id: {state: 'ok', source: 'fixture-private', count: 1}}});
            }""")
            self.select(panel)

        def stop(panel):
            self.assert_retryable(panel, "商品行信息")
            self.assertNotIn("fixture-private", panel.inner_text("#hint"))
            panel.click("#cancel")

        status = self.drive(("标签页读取商品", choose), ("读取失败", stop))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertNotIn("fixture-private", self.messages())
        self.assertFalse(self.actions)

    def test_read_again_only_shows_review_until_authorized(self):
        def retry(panel):
            self.assert_retryable(panel, "尚未勾选")
            self.select(panel)

        def stop(panel):
            self.assertIn("SKU 22", panel.inner_text("#summary"))
            self.assertTrue(panel.is_hidden("#read"))
            self.assertEqual(panel.input_value("#recipient"), "")
            self.assertEqual(panel.input_value("#address"), "")
            panel.click("#cancel")

        status = self.drive(("标签页读取商品", lambda p: p.click("#read")),
                            ("读取失败", retry), ("确认任务明细", stop))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertFalse(self.actions)
        self.assertFalse(list(self.home.iterdir()))

    def test_read_errors_do_not_retry_automatically_or_extend_deadline(self):
        self.routes[CART] = self.routes[CART].replace("&skuId=22", "")

        def retry(panel):
            self.assert_retryable(panel, "SKU")
            self.assertIn("剩余 5 秒", panel.inner_text("#expiry"))
            self.clock.pause(2)
            panel.click("#read")

        status = self.drive(("标签页读取商品", self.select), ("读取失败", retry),
                            ("读取失败", lambda p: self.assert_retryable(p, "SKU")))
        self.assertEqual(status, TaskStatus.FAILED)
        self.assertEqual(self.messages().count("读取失败"), 2)
        self.assertIn("授权超时", self.messages())
        self.assertEqual(self.clock.elapsed, 5)
        self.assertFalse(self.actions)

    def test_duplicate_sku_does_not_freeze_invalid_selection(self):
        self.routes[CART] = self.routes[CART].replace("skuId=21", "skuId=22")
        self.task.taobao_mode = "dry-run"

        def choose(panel):
            self.page.check("#first")
            self.select(panel)

        def retry(panel):
            self.assert_retryable(panel, "重复商品行")
            self.page.uncheck("#first")
            panel.click("#read")

        status = self.drive(("标签页读取商品", choose), ("读取失败", retry),
                            ("确认任务明细", self.authorize))
        self.assertEqual(status, TaskStatus.REHEARSED)
        self.assertEqual(self.actions, self.checkout)

    def test_read_script_error_and_count_mismatch_can_be_corrected(self):
        def choose(panel):
            self.page.evaluate("""() => {
                const read = window.secKillScheduled;
                window.secKillScheduled = () => {
                    window.secKillScheduled = read;
                    throw new Error('fixture-private');
                };
            }""")
            self.select(panel)

        def mismatch(panel):
            self.assert_retryable(panel, "暂时无法读取")
            self.assertNotIn("fixture-private", panel.inner_text("#hint"))
            self.page.evaluate("document.querySelector('output').innerText = '已选商品 2 件'")
            panel.click("#read")

        def retry(panel):
            self.assert_retryable(panel, "官网汇总")
            self.page.uncheck("#second")
            self.select(panel)

        status = self.drive(("标签页读取商品", choose), ("读取失败", mismatch), ("读取失败", retry),
                            ("确认任务明细", lambda p: p.click("#cancel")))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertNotIn("fixture-private", self.messages())
        self.assertFalse(self.actions)

    def test_read_retry_stops_on_expired_login(self):
        def expire(panel):
            self.page.evaluate("document.body.prepend('请重新登录')")
            panel.click("#read")

        status = self.drive(("标签页读取商品", lambda p: p.click("#read")), ("读取失败", expire))
        self.assertEqual(status, TaskStatus.FAILED)
        self.assertIn("登录已失效", self.messages())
        self.assertEqual(self.messages().count("读取失败"), 1)
        self.assertFalse(self.actions)

    def test_read_retry_stops_at_target_after_page_change(self):
        self.task.target_time = self.clock.start + timedelta(seconds=2)

        def loading(panel):
            self.page.evaluate("document.querySelector('main').hidden = true")
            panel.click("#read")

        def retry(panel):
            self.assert_retryable(panel, "加载完整")
            self.assertIn("剩余 2 秒", panel.inner_text("#expiry"))
            self.page.evaluate("document.querySelector('main').hidden = false")
            self.select(panel)
            self.clock.pause(2)

        status = self.drive(("标签页读取商品", loading), ("读取失败", retry))
        self.assertEqual(status, TaskStatus.FAILED)
        self.assertIn("已过目标时间", self.messages())
        self.assertNotIn("确认任务明细", self.messages())
        self.assertFalse(self.actions)

    def test_cancel_during_failed_read_is_final(self):
        snapshot = ScheduledCheckout._snapshot

        def cancel_on_read(checkout):
            checkout.panel.click("#cancel")
            return snapshot(checkout)

        with patch.object(ScheduledCheckout, "_snapshot", cancel_on_read):
            status = self.drive(("标签页读取商品", lambda p: p.click("#read")))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertNotIn("读取失败", self.messages())
        self.assertFalse(self.actions)

    def test_close_panel_after_read_error(self):
        status = self.drive(("标签页读取商品", lambda p: p.click("#read")), ("读取失败", lambda p: p.close()))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertFalse(self.actions)

    def test_close_cart_after_read_error(self):
        status = self.drive(("标签页读取商品", lambda p: p.click("#read")),
                            ("读取失败", lambda p: self.page.close()))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertFalse(self.actions)

    def test_cancel_countdown(self):
        self.assertEqual(self.scheduled(("已授权", lambda p: p.click("#cancel"))), TaskStatus.CANCELLED)
        self.assertFalse(self.actions)
        self.assertFalse(list(self.home.iterdir()))

    def test_cancel_at_deadline(self):
        self.assertEqual(self.scheduled(("正在复核购物车", lambda p: self.scheduler.stop())), TaskStatus.CANCELLED)
        self.assertFalse(self.actions)

    def test_target_reached_during_preparation(self):
        def too_late(panel):
            self.authorize(panel)
            self.clock.pause(20)

        self.assertEqual(self.drive(("标签页读取商品", self.select), ("确认任务明细", too_late)), TaskStatus.FAILED)
        self.assertFalse(self.actions)

    def test_past_time_refused_before_browser_launch(self):
        self.task.target_time = self.clock.start - timedelta(seconds=1)
        scheduler = SeckillScheduler(self.task, self.adapter, Mock(), self.bus, self.clock)
        with patch("seckill.core.scheduler.BrowserSession") as browser:
            scheduler.run()
        browser.assert_not_called()
        self.assertEqual(scheduler.status, TaskStatus.FAILED)
        self.assertIn("北京时间已过", self.messages())

    def test_clock_rollback(self):
        self.assertEqual(self.scheduled(("已授权", lambda p: setattr(self.clock, "jump", -10))), TaskStatus.FAILED)
        self.assertIn("系统时间", self.messages())
        self.assertFalse(self.actions)

    def test_clock_jumps_forward(self):
        self.assertEqual(self.scheduled(("已授权", lambda p: setattr(self.clock, "jump", 20))), TaskStatus.FAILED)
        self.assertIn("系统时间", self.messages())
        self.assertFalse(self.actions)

    def test_sleep_past_target(self):
        self.assertEqual(self.scheduled(("已授权", lambda p: self.clock.pause(25))), TaskStatus.FAILED)
        self.assertIn("错过", self.messages())
        self.assertFalse(self.actions)

    def test_selection_changed_and_restored(self):
        def reselect(panel):
            self.page.uncheck("#second")
            self.page.check("#second")

        self.assertEqual(self.scheduled(("已授权", reselect)), TaskStatus.FAILED)
        self.assertFalse(self.actions)

    def test_quantity_changed(self):
        change = lambda p: self.page.locator("input[type=number]").last.fill("2")
        self.assertEqual(self.scheduled(("已授权", change)), TaskStatus.FAILED)
        self.assertFalse(self.actions)

    def test_sold_out_at_target(self):
        change = lambda p: self.page.locator("main span").last.evaluate("el => el.innerText = '已售罄'")
        self.assertEqual(self.scheduled(("正在复核购物车", change)), TaskStatus.FAILED)
        self.assertIn("库存不足", self.messages())
        self.assertFalse(self.actions)

    def test_challenge(self):
        change = lambda p: self.page.evaluate("document.body.prepend('请完成验证')")
        self.assertEqual(self.scheduled(("已授权", change)), TaskStatus.FAILED)
        self.assertIn("验证", self.messages())
        self.assertFalse(self.actions)

    def test_restart_cannot_reuse_slot(self):
        marker = self.home / "taobao-once" / str(int(self.task.target_time.timestamp()))
        marker.parent.mkdir()
        marker.touch()
        self.assertEqual(self.scheduled(), TaskStatus.FAILED)
        self.assertIn("已执行过一次", self.messages())
        self.assertFalse(self.actions)

    def test_marker_failure(self):
        with patch("seckill.adapters.taobao_scheduled.data_dir", side_effect=PermissionError):
            self.assertEqual(self.scheduled(), TaskStatus.FAILED)
        self.assertIn("无法记录", self.messages())
        self.assertFalse(self.actions)

    def reject_review(self, old, new):
        self.assertIn(old, self.routes[ORDER])
        self.routes[ORDER] = self.routes[ORDER].replace(old, new)
        self.assertEqual(self.scheduled(), TaskStatus.FAILED, self.messages())
        self.assertEqual(self.actions, self.checkout)

    def test_expired_login(self):
        self.reject_review("确认订单", "确认订单 请重新登录")
        self.assertIn("登录已失效", self.messages())

    def test_stock_on_confirmation_page(self):
        self.reject_review("确认订单", "确认订单 库存不足")

    def test_max_exceeded_by_one_cent(self):
        self.reject_review("￥19.90", "￥19.91")
        self.assertIn("超过上限", self.messages())

    def test_multiple_totals_take_max_for_limit_protection(self):
        self.reject_review("￥19.90", "￥19.90</p><p>实付金额 ￥19.91")
        self.assertIn("超过上限", self.messages())

    def test_thousands_comma_total_over_limit_still_blocked(self):
        self.reject_review("￥19.90", "￥1,299.00")
        self.assertIn("超过上限", self.messages())

    def test_ambiguous_submit(self):
        self.reject_review("<section>", "<button>提交订单</button><section>")

    def test_ambiguous_action_label(self):
        self.routes[ORDER] = self.routes[ORDER].replace(
            '<button id="submitOrder">提交订单</button>', '<button id="submitOrder">确认提交</button>'
        ).replace('<button onclick="recordAction(\'pay\')">立即支付</button>', '')
        self.assertEqual(self.scheduled(), TaskStatus.FAILED, self.messages())
        self.assertEqual(self.actions, self.checkout)

    def test_reject_old_receipt_before_submission(self):
        self.reject_review("<section></section>", "<section>" + RECEIPT + "</section>")

    def test_price_changed_on_mouse_down(self):
        self.reject_review('id="submitOrder"', """id="submitOrder"
            onmousedown="this.previousElementSibling.innerText = '实付款 ￥99.00'" """)

    def test_dry_run_also_checks_limit(self):
        self.task.taobao_mode = "dry-run"
        self.reject_review("￥19.90", "￥20.00")
        self.assertNotIn("演练通过", self.messages())

    def test_checkout_timeout(self):
        self.routes[ORDER] = "<p>加载中</p>"
        self.assertEqual(self.scheduled(), TaskStatus.FAILED)
        self.assertEqual(self.actions, self.checkout)
        self.assertIn("超时", self.messages())

    def test_no_receipt_never_retries(self):
        self.routes[ORDER] = self.routes[ORDER].replace(RECEIPT, "订单提交成功")
        self.assertEqual(self.scheduled(), TaskStatus.FAILED)
        self.assertIn("勿重复提交", self.messages())
        self.assertEqual(self.actions, self.submitted)
        self.assertEqual(len(list((self.home / "taobao-once").iterdir())), 1)

    def test_cancel_after_submit_is_uncertain(self):
        self.assertEqual(self.scheduled(("已尝试提交", lambda p: self.scheduler.stop())), TaskStatus.FAILED)
        self.assertIn("勿重复提交", self.messages())
        self.assertEqual(self.actions, self.submitted)

    def test_new_cart_div_btn_coupon_checkout_and_fixed_limit(self):
        self.task.taobao_mode = "dry-run"
        self.routes[CART] = self.routes[CART].replace(
            '<input type="number" value="1">',
            '<div class="quantity"><button disabled>−</button>'
            '<input disabled value="1" max="1"><button disabled>+</button>'
            '<span class="quantityLimit">限购1件</span></div>'
            '<button type="button" onclick="recordAction(\'row-btn\')">去结算</button>',
        ).replace(
            '<button id="checkout">结算</button>',
            '<aside class="settlementCard"><div class="title--a1b2">结算明细</div>'
            '<button type="button" onclick="recordAction(\'coupon\')">领券</button>'
            '<a href="javascript:void(0)" onclick="recordAction(\'addon\')">去凑单</a>'
            '<div id="checkout" class="btn--Q3S8InIj"><span>领券结算</span><span class="sub--xyz">共减￥5</span></div>'
            '</aside>'
            '<div style="opacity:0"><div class="btn--ghost">结算</div></div>',
        )

        def choose(panel):
            self.page.check("#second")
            self.page.click("#checkout span")
            self.assertFalse(self.actions)
            panel.click("#read")

        def verify_and_authorize(panel):
            summary = panel.inner_text("#summary")
            self.assertIn("商品 18 · SKU 22\n规格 B × 1", summary)
            self.assertIn("结算按钮 可用（来源 按钮类名，候选数 1）", summary)
            self.authorize(panel)

        status = self.drive(("标签页读取商品", choose), ("确认任务明细", verify_and_authorize))
        self.assertEqual(status, TaskStatus.REHEARSED, self.messages())
        self.assertEqual(self.actions, self.checkout)
        self.assertFalse(list(self.home.iterdir()))

    def test_new_cart_clickable_div_and_shadow_dom_checkout(self):
        self.task.taobao_mode = "dry-run"
        self.routes[CART] = self.routes[CART].replace(
            '<main>', '<div class="cart-shell scroll-disabled"><main>'
        ).replace(
            '<button id="checkout">结算</button>',
            '</div><div id="shadow-bar"></div>'
        ).replace(
            "document.querySelector('#checkout').onclick = () => {",
            """const shadowHost = document.querySelector('#shadow-bar');
            const shadow = shadowHost.attachShadow({mode: 'open'});
            shadow.innerHTML = '<div id="shadow-go" style="cursor:pointer"><span>去结算(1)</span></div>';
            shadow.querySelector('#shadow-go').onclick = () => {"""
        )

        def choose(panel):
            self.page.check("#second")
            self.page.locator("#shadow-bar").locator("#shadow-go span").click()
            self.assertFalse(self.actions)
            panel.click("#read")

        def verify_and_authorize(panel):
            self.assertIn("结算按钮 可用（来源 可点击文本，候选数 1）", panel.inner_text("#summary"))
            self.authorize(panel)

        status = self.drive(("标签页读取商品", choose), ("确认任务明细", verify_and_authorize))
        self.assertEqual(status, TaskStatus.REHEARSED, self.messages())
        self.assertEqual(self.actions, self.checkout)

    def test_classic_j_go_with_j_small_submit_prefers_primary(self):
        self.task.taobao_mode = "dry-run"
        self.routes[CART] = self.routes[CART].replace(
            '<button id="checkout">结算</button>',
            '<a id="J_SmallSubmit" class="submit-btn" href="javascript:void(0)" '
            'onclick="recordAction(\'small\')">结 算</a>'
            '<a id="J_Go" class="submit-btn" href="javascript:void(0)">结 算</a>',
        ).replace("document.querySelector('#checkout')", "document.querySelector('#J_Go')")

        def verify_and_authorize(panel):
            self.assertIn("结算按钮 可用（来源 固定 ID，候选数 1）", panel.inner_text("#summary"))
            self.authorize(panel)

        status = self.drive(("标签页读取商品", self.select), ("确认任务明细", verify_and_authorize))
        self.assertEqual(status, TaskStatus.REHEARSED, self.messages())
        self.assertEqual(self.actions, self.checkout)

    def test_checkout_missing_reports_sanitized_diagnostic(self):
        self.routes[CART] = self.routes[CART].replace(
            '<button id="checkout">结算</button>',
            '<p>结算明细</p><button id="checkout" style="display:none">结算</button>',
        )

        def stop(panel):
            self.assert_retryable(panel, "未找到购物车结算按钮")
            self.assertIn("结算按钮 缺失（来源 无，候选数 0，原因 未命中结算按钮选择器）", panel.inner_text("#hint"))
            self.assertNotIn("模拟商品", panel.inner_text("#hint"))
            panel.click("#cancel")

        with patch("seckill.adapters.taobao_scheduled.logger.warning") as warning:
            status = self.drive(("标签页读取商品", self.select), ("读取失败", stop))
        self.assertEqual(status, TaskStatus.CANCELLED)
        warning.assert_called_once()
        self.assertIn("结算按钮 缺失", warning.call_args.args[1])
        self.assertNotIn("模拟商品", warning.call_args.args[1])
        self.assertFalse(self.actions)

    def test_checkout_disabled_without_presale_rejected_with_reason(self):
        cases = [
            ('<div id="checkout" class="btn--Q3S8InIj btn-disabled--abc">结算</div>', "来源 按钮类名，候选数 1，原因 禁用样式类"),
            ('<div id="checkout" class="btn--Q3S8InIj" style="pointer-events:none">结算</div>', "来源 按钮类名，候选数 1，原因 禁止指针点击"),
            ('<div id="checkout" class="btn--Q3S8InIj" aria-disabled="true">结算</div>', "来源 按钮类名，候选数 1，原因 aria-disabled 禁用"),
            ('<div id="checkout" class="btn--Q3S8InIj" disabled>结算</div>', "来源 按钮类名，候选数 1，原因 disabled 属性禁用"),
        ]
        for markup, expected_diag in cases:
            with self.subTest(expected_diag=expected_diag):
                self.setUp()
                self.routes[CART] = self.routes[CART].replace('<button id="checkout">结算</button>', markup)

                def stop(panel):
                    self.assert_retryable(panel, "当前不可点击")
                    self.assertIn(expected_diag, panel.inner_text("#hint"))
                    panel.click("#cancel")

                status = self.drive(("标签页读取商品", self.select), ("读取失败", stop))
                self.assertEqual(status, TaskStatus.CANCELLED)
                self.assertFalse(self.actions)

    def test_checkout_ambiguous_buttons_refused(self):
        self.routes[CART] = self.routes[CART].replace(
            '<button id="checkout">结算</button>',
            '<div id="checkout" class="btn--shop">去结算</div><div class="btn--footer">结算</div>',
        )

        def stop(panel):
            self.assert_retryable(panel, "多个结算按钮候选")
            self.assertIn("结算按钮 歧义（来源 按钮类名，候选数 2，原因 存在多个可见候选）", panel.inner_text("#hint"))
            panel.click("#cancel")

        status = self.drive(("标签页读取商品", self.select), ("读取失败", stop))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertFalse(self.actions)

    def test_bad_checkout_diagnostic_cannot_echo_page_data(self):
        def choose(panel):
            self.page.evaluate("""() => {
                window.secKillScheduled = () => ({error: 'checkout-disabled',
                    checkout: {state: 'disabled', source: 'fixture-private', count: 1, reason: 'secret-dom'}});
            }""")
            self.select(panel)

        def stop(panel):
            self.assert_retryable(panel, "当前不可点击")
            self.assertNotIn("fixture-private", panel.inner_text("#hint"))
            self.assertNotIn("secret-dom", panel.inner_text("#hint"))
            panel.click("#cancel")

        status = self.drive(("标签页读取商品", choose), ("读取失败", stop))
        self.assertEqual(status, TaskStatus.CANCELLED)
        self.assertNotIn("fixture-private", self.messages())
        self.assertNotIn("secret-dom", self.messages())
        self.assertFalse(self.actions)

    def test_checkout_dynamically_rendered_can_retry_read(self):
        self.task.taobao_mode = "dry-run"
        self.routes[CART] = self.routes[CART].replace(
            '<button id="checkout">结算</button>',
            '<p>结算明细</p><div id="bar"></div>',
        ).replace("document.querySelector('#checkout').onclick", "window.checkoutHandler")

        def mount_and_retry(panel):
            self.assert_retryable(panel, "结算按钮 缺失")
            self.page.evaluate("""() => {
                const btn = document.createElement('div');
                btn.className = 'submit-btn--dyn';
                btn.textContent = '领券结算(1)';
                btn.onclick = window.checkoutHandler;
                document.querySelector('#bar').appendChild(btn);
            }""")
            panel.click("#read")

        status = self.drive(
            ("标签页读取商品", self.select),
            ("读取失败", mount_and_retry),
            ("确认任务明细", self.authorize),
        )
        self.assertEqual(status, TaskStatus.REHEARSED, self.messages())
        self.assertEqual(self.actions, self.checkout)

    def test_presale_disabled_checkout_waits_and_fires_when_enabled_at_target(self):
        self.routes[CART] = self.routes[CART].replace(
            '<input type="number" value="1">',
            '<div class="quantity"><input disabled value="1" max="1"><span class="quantityLimit">限购1件</span></div>'
            '<span>20:00 开抢</span>',
        ).replace(
            '<button id="checkout">结算</button>',
            '<p>结算明细</p><div id="checkout" class="btn--Q3S8InIj btn-disabled--pre">待开售</div>',
        )

        orig_pause = self.clock.pause
        enabled = {"done": False}

        def enable_shortly_after_target(seconds):
            orig_pause(seconds)
            if not enabled["done"] and self.clock.elapsed >= 20.2:
                enabled["done"] = True
                self.page.evaluate("""() => {
                    const el = document.querySelector('#checkout');
                    el.className = 'btn--Q3S8InIj';
                    el.textContent = '领券结算';
                }""")

        def verify_presale_and_authorize(panel):
            summary = panel.inner_text("#summary")
            self.assertIn("结算按钮暂不可点", summary)
            self.assertIn("未开售或倒计时暂不可点", summary)
            self.authorize(panel)

        with patch.object(ScheduledCheckout, "_pause", lambda _self, s: enable_shortly_after_target(s)):
            status = self.drive(("标签页读取商品", self.select), ("确认任务明细", verify_presale_and_authorize))
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, self.submitted)
        self.assertGreaterEqual(self.clock.elapsed, 20.2)

    def test_presale_still_disabled_at_target_halts_without_click(self):
        self.routes[CART] = self.routes[CART].replace(
            '<span class="sku">规格 B</span>',
            '<span class="sku">规格 B</span><span>即将开售</span>',
        ).replace(
            '<button id="checkout">结算</button>',
            '<div id="checkout" class="btn--Q3S8InIj btn-disabled--pre">结算</div>',
        )

        status = self.scheduled()
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertFalse(self.actions)
        self.assertFalse(list(self.home.iterdir()))

    def test_presale_price_over_limit_still_blocked(self):
        self.routes[CART] = self.routes[CART].replace(
            '<span class="sku">规格 B</span>',
            '<span class="sku">规格 B</span><span>即将开抢</span>',
        ).replace(
            '<button id="checkout">结算</button>',
            '<div id="checkout" class="btn--Q3S8InIj btn-disabled--pre">结算</div>',
        )
        self.routes[ORDER] = self.routes[ORDER].replace("￥19.90", "￥19.91")

        def unlock_at_target(panel):
            self.page.evaluate("document.querySelector('#checkout').className = 'btn--Q3S8InIj'")

        status = self.scheduled(("正在复核购物车", unlock_at_target))
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("超过上限", self.messages())
        self.assertEqual(self.actions, self.checkout)

    def authorize_default_address(self, panel):
        self.assertEqual(panel.input_value("#address"), "")
        self.assertEqual(panel.input_value("#recipient"), "")
        self.assertIn("默认使用淘宝账号", panel.inner_text("section"))
        panel.click("#confirm")

    def test_default_address_dry_run_blank_fields(self):
        self.task.taobao_mode = "dry-run"
        self.routes[ORDER] = self.routes[ORDER].replace(
            "<p>寄送至：测试街 1 号</p><p>收货人：甲 1****2</p>",
            "<section class='addr'><h2>确认收货地址</h2><p>默认地址 某市某路 8 号</p>"
            "<p>张某 138****1234</p><button type='button'>使用新地址</button></section>",
        )
        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
        )
        self.assertEqual(status, TaskStatus.REHEARSED, self.messages())
        self.assertEqual(self.actions, self.checkout)
        self.assertFalse(list(self.home.iterdir()))

    def test_default_address_auto_submit_blank_fields(self):
        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
        )
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertIn("保留浏览器", self.messages())
        self.assertEqual(self.actions, self.submitted)
        self.assertIsNone(self.page.evaluate("() => window.secKillScheduled('any', {quickSubmit: true}, 1000)"))
        marker, = (self.home / "taobao-once").iterdir()
        self.assertEqual(marker.read_bytes(), b"")

    def test_default_address_over_limit_still_blocked(self):
        self.routes[ORDER] = self.routes[ORDER].replace("￥19.90", "￥19.91")
        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
        )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("超过上限", self.messages())
        self.assertEqual(self.actions, self.checkout)

    def test_order_page_skips_missing_sku_address_and_unreadable_total(self):
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <div class="summary--hash"><p>支付方式：支付宝 / 微信支付</p></div>
            <div class="btn--payNow" onclick="done()">立即支付</div>
            <section></section>
            <script>
            function done() {
                recordAction('submit');
                document.querySelector('section').innerText = '""" + RECEIPT + """';
            }
            </script>"""
        with patch("seckill.adapters.taobao_scheduled.logger.info") as info_log:
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
            )
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, self.submitted)
        self.assertTrue(any("实付金额未读出" in call.args[0] for call in info_log.call_args_list))
        self.assertEqual(len(list((self.home / "taobao-once").iterdir())), 1)

    def test_checkout_div_triggers_hidden_form_request_submit(self):
        self.task.taobao_mode = "dry-run"
        self.routes[CART] = self.routes[CART].replace(
            '<button id="checkout">结算</button>',
            '<div id="checkout" class="btn--Q3S8InIj"><span>领券结算</span></div>'
            '<form id="J_Form" action="https://buy.taobao.com/order/confirm_order.htm" method="post"></form>',
        ).replace(
            "if (window.popup) window.open(url);\n    else location.href = url;",
            "setTimeout(() => document.querySelector('#J_Form').requestSubmit(), 10);",
        )

        orig_pause = self.clock.pause

        def pause_with_yield(checkout_self, seconds):
            orig_pause(seconds)
            checkout_self.page.wait_for_timeout(20)

        def choose(panel):
            self.page.check("#second")
            self.page.evaluate("document.querySelector('#J_Form').requestSubmit()")
            self.assertEqual(self.page.url, CART)
            panel.click("#read")

        with patch.object(ScheduledCheckout, "_pause", pause_with_yield):
            status = self.drive(
                ("标签页读取商品", choose),
                ("确认任务明细", self.authorize_default_address),
            )
        self.assertEqual(status, TaskStatus.REHEARSED, self.messages())
        self.assertIn("已点击结算，正在等待淘宝确认订单页", self.messages())
        self.assertIn("已进入确认订单页，正在定位立即支付/提交按钮", self.messages())
        self.assertEqual(self.actions, self.checkout)

    def test_checkout_opens_noopener_popup_order_tab(self):
        self.task.taobao_mode = "dry-run"
        self.routes[CART] = self.routes[CART].replace(
            "if (window.popup) window.open(url);",
            "if (true) window.open(url, '_blank', 'noopener');",
        )
        orig_pause = self.clock.pause

        def pause_with_yield(checkout_self, seconds):
            orig_pause(seconds)
            checkout_self.page.wait_for_timeout(25)

        with patch.object(ScheduledCheckout, "_pause", pause_with_yield), \
                patch.object(type(self.page), "opener", lambda _self: None):
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
            )
        self.assertEqual(status, TaskStatus.REHEARSED, self.messages())
        self.assertEqual(self.actions, self.checkout)

    def test_modern_order_page_split_total_and_short_label(self):
        self.task.taobao_mode = "dry-run"
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <h2>收货地址</h2><p>默认地址 某市某路 8 号</p><p>张某 138****1234</p>
            <article>
              <a href="https://item.taobao.com/item.htm?id=18&skuId=22">模拟商品</a>
              <span class="sku">规格 B</span><span class="quantity">1</span>
            </article>
            <p>共 1 件</p><p>包邮</p>
            <p>实付（含运费）</p><p>￥19.90</p>
            <div class="btn--orderSubmit" onclick="recordAction('submit')">提交订单</div>"""
        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
        )
        self.assertEqual(status, TaskStatus.REHEARSED, self.messages())
        self.assertEqual(self.actions, self.checkout)

    def test_checkout_stays_on_cart_times_out_bounded_with_diagnostic_and_logs(self):
        self.task.taobao_mode = "dry-run"
        self.task.timeout_seconds = 60
        self.routes[CART] = self.routes[CART].replace(
            "if (window.popup) window.open(url);\n    else location.href = url;",
            "/* stayed on cart without navigating */",
        )
        with patch("seckill.adapters.taobao_scheduled.logger.info") as info_log, \
                patch("seckill.adapters.taobao_scheduled.logger.warning") as warn_log:
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
            )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertLess(self.clock.elapsed, 50)
        self.assertIn("已点击结算，正在等待淘宝确认订单页", self.messages())
        self.assertIn("页面仍停留在购物车", self.messages())
        self.assertIn("页域 购物车，页面状态 cart，点击放行 checkout，订单标签页 0", self.messages())
        self.assertTrue(any("已点击结算按钮" in call.args[0] for call in info_log.call_args_list))
        self.assertTrue(any("页面仍停留在购物车" in str(call.args) for call in warn_log.call_args_list))
        self.assertEqual(self.actions, self.checkout)

    def test_modern_submit_button_variants_and_immediate_pay(self):
        base = """<!doctype html><meta charset=utf-8>
            <h2>收货地址</h2><p>默认地址 某市某路 8 号</p>
            <p>支付方式：支付宝 / 微信支付 / 花呗</p>
            <p>实付款</p><p>￥</p><p>19.90</p>
            __BTN__
            <section></section>
            <script>
            function done() {
                recordAction('submit');
                document.querySelector('section').innerText = '""" + RECEIPT + """';
            }
            </script>"""
        variants = [
            ("immediate-pay-div-class", '<div class="btn--pay1" onclick="done()">立即支付</div>'),
            ("immediate-pay-hash-text-only", '<div class="x9k--a1b2" onclick="done()"><span>立即支付</span></div>'),
            ("immediate-pay-flex-right-innermost",
             '<div style="width:420px;display:flex;justify-content:flex-end">'
             '<div class="cell--r" style="width:90px" onclick="done()"><span>立即支付</span></div></div>'),
            ("immediate-pay-multiline-price", '<div class="btn--pay2" onclick="done()"><span>立即支付</span><span>￥19.90</span></div>'),
            ("immediate-pay-spaced", '<div class="x9k--sp" onclick="done()">立 即 支 付</div>'),
            ("immediate-checkout-inline-price", '<div class="go--hash" onclick="done()">立即结算 ￥19.90</div>'),
            ("immediate-checkout-span", '<div class="wrap--h" onclick="done()"><span>立即结算</span></div>'),
            ("multiline-price", '<div class="btn--Q3S8InIj" onclick="done()"><span>提交订单</span><span>￥19.90</span></div>'),
            ("spaced", '<div class="btn--a1" onclick="done()">提 交 订 单</div>'),
            ("buy-now-order", '<div class="btn--a2" onclick="done()">立即下单</div>'),
            ("submit-and-pay", '<div class="submit-btn--a3" onclick="done()">提交并付款</div>'),
            ("input-value", '<input type="submit" value="提交订单" onclick="done()">'),
            ("aria-label", '<div class="btn--a4" aria-label="提交订单" onclick="done()" style="width:80px;height:30px"></div>'),
            ("order-page-pay-fallback", '<div class="btn--a5" onclick="done()">立即付款</div>'),
        ]
        for name, btn_html in variants:
            with self.subTest(variant=name):
                self.setUp()
                self.routes[ORDER] = base.replace("__BTN__", btn_html)
                status = self.drive(
                    ("标签页读取商品", self.select),
                    ("确认任务明细", self.authorize_default_address),
                )
                self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
                self.assertEqual(self.actions, self.submitted)

    def test_immediate_pay_dry_run_locates_button_with_zero_submit(self):
        self.task.taobao_mode = "dry-run"
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <p>支付方式：支付宝 微信支付</p>
            <p>实付款 ￥19.90</p>
            <div class="x9k--a1b2" onclick="recordAction('submit')"><span>立即支付</span></div>"""
        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
        )
        self.assertEqual(status, TaskStatus.REHEARSED, self.messages())
        self.assertIn("演练通过：已进入确认订单页并定位到提交按钮，未提交", self.messages())
        self.assertEqual(self.actions, self.checkout)
        self.assertFalse(list(self.home.iterdir()))

    def test_immediate_pay_redirects_to_cashier_and_stops_without_paying(self):
        cashier = "https://cashier.alipay.com/pay"
        self.routes[cashier] = """<!doctype html><meta charset=utf-8>
            <h1>支付宝收银台</h1><button onclick="recordAction('cashier-pay')">立即支付</button>"""
        self.routes[ORDER] = f"""<!doctype html><meta charset=utf-8>
            <p>支付方式：支付宝 微信支付</p>
            <p>实付款 ￥19.90</p>
            <div class="btn--pay" onclick="recordAction('submit'); location.href='{cashier}'">立即支付</div>"""
        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
        )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("勿重复提交", self.messages())
        self.assertEqual(self.actions, self.submitted)
        self.assertEqual(len(list((self.home / "taobao-once").iterdir())), 1)

    def test_submit_button_in_shadow_dom_and_same_origin_iframe(self):
        shadow_order = """<!doctype html><meta charset=utf-8>
            <h1>确认订单</h1><p>寄送至：测试街 1 号</p><p>收货人：甲 1****2</p>
            <article>
              <a href="https://item.taobao.com/item.htm?id=18&skuId=22">模拟商品</a>
              <span class="sku">规格 B</span><span class="quantity">数量 1</span>
            </article>
            <p>共 1 件商品</p><p>运费 ￥3.00</p><p>实付款 ￥19.90</p>
            <div id="submit-host"></div><section></section>
            <script>
            const shadow = document.querySelector('#submit-host').attachShadow({mode: 'open'});
            shadow.innerHTML = '<div class="btn--sh" style="cursor:pointer">确认下单</div>';
            shadow.querySelector('.btn--sh').onclick = () => {
                recordAction('submit');
                document.querySelector('section').innerText = '""" + RECEIPT + """';
            };
            </script>"""
        self.routes[ORDER] = shadow_order
        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
        )
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, self.submitted)

        self.setUp()
        iframe_url = "https://buy.taobao.com/order/submit_bar.htm"
        self.routes[iframe_url] = """<!doctype html><meta charset=utf-8>
            <div class="btn--if" onclick="parent.submitFromFrame()">提交订单</div>"""
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <h1>确认订单</h1><p>寄送至：测试街 1 号</p><p>收货人：甲 1****2</p>
            <article>
              <a href="https://item.taobao.com/item.htm?id=18&skuId=22">模拟商品</a>
              <span class="sku">规格 B</span><span class="quantity">数量 1</span>
            </article>
            <p>共 1 件商品</p><p>运费 ￥3.00</p><p>实付款 ￥19.90</p>
            <iframe src="https://buy.taobao.com/order/submit_bar.htm" width="200" height="60"></iframe>
            <section></section>
            <script>
            window.submitFromFrame = () => {
                recordAction('submit');
                document.querySelector('section').innerText = '""" + RECEIPT + """';
            };
            </script>"""
        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
        )
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, self.submitted)

    def test_cashier_modal_pay_button_strictly_blocked(self):
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <h1>确认订单</h1><p>实付款 ￥19.90</p>
            <div role="dialog" class="cashier-modal">
              <p>支付宝收银台 扫码支付</p>
              <button onclick="recordAction('pay')">立即支付</button>
            </div>"""
        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
        )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("缺失项 提交订单文案", self.messages())
        self.assertIn("收银台排除 是", self.messages())
        self.assertEqual(self.actions, self.checkout)

    def test_password_prompt_on_order_page_strictly_blocked(self):
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <h1>确认订单</h1><p>实付款 ￥19.90</p>
            <input type="password" placeholder="支付密码">
            <button onclick="recordAction('pay')">立即支付</button>"""
        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
        )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("登录已失效", self.messages())
        self.assertEqual(self.actions, self.checkout)

    def test_order_page_submit_div_triggers_hidden_form_request_submit(self):
        self.routes[ORDER] = self.routes[ORDER].replace(
            '<button id="submitOrder">提交订单</button>',
            '<div class="btn--submit" onclick="triggerSubmit()">提交订单</div>'
            '<form id="orderForm"><input type="hidden" name="x" value="1"></form>',
        ).replace(
            "document.querySelector('#submitOrder').onclick = () => {",
            """document.querySelector('#orderForm').onsubmit = e => {
                e.preventDefault();
                recordAction('submit');
                document.querySelector('section').innerText = '""" + RECEIPT + """';
            };
            window.triggerSubmit = () => setTimeout(() => document.querySelector('#orderForm').requestSubmit(), 10);
            if (false) {""",
        )
        orig_pause = self.clock.pause

        def pause_with_yield(checkout_self, seconds):
            orig_pause(seconds)
            checkout_self.page.wait_for_timeout(20)

        with patch.object(ScheduledCheckout, "_pause", pause_with_yield):
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
            )
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, self.submitted)

    def test_order_page_missing_submit_reports_context_and_keyword_probe(self):
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <h1>确认订单</h1><p>实付款 ￥19.90</p>
            <div>秘密商品支付说明</div><span>结算提示信息</span>"""
        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
        )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("缺失项 提交订单文案", self.messages())
        self.assertIn(
            "提交按钮 缺失（来源 无，候选数 0，原因 未命中提交按钮选择器，同源框架 0，影子根 0，收银台排除 否，关键词节点 3(div:1/span:1/other:1)）",
            self.messages(),
        )
        self.assertNotIn("秘密商品", self.messages())
        self.assertEqual(self.actions, self.checkout)

    def test_post_submit_challenge_popup_keeps_browser_open_and_allows_user_interaction(self):
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <p>支付方式：支付宝 微信支付</p><p>实付款 ￥19.90</p>
            <div class="btn--pay" id="payBtn" onclick="onPay()">立即支付</div>
            <div id="popup" hidden>
              <p>请完成安全验证 滑块验证</p>
              <form id="verifyForm" onsubmit="event.preventDefault(); recordAction('user-form')">
                <button type="submit" id="verifyBtn" onclick="recordAction('user-verify')">完成验证</button>
              </form>
              <button id="manualPay" onclick="recordAction('user-pay')">立即支付</button>
            </div>
            <script>
            let paid = false;
            function onPay() {
                if (paid) return;
                paid = true;
                recordAction('submit');
                document.querySelector('#popup').hidden = false;
            }
            </script>"""

        def handle_handoff(page):
            self.browser_session.close.assert_not_called()
            self.assertEqual(self.actions, self.submitted)
            self.assertIsNone(page.evaluate("() => window.secKillScheduled('any', {quickSubmit: true}, 1000)"))
            page.click("#verifyBtn")
            page.click("#manualPay")
            self.assertIn(("user-verify",), self.actions)
            self.assertIn(("user-form",), self.actions)
            self.assertIn(("user-pay",), self.actions)
            page.close()

        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
            ("保留浏览器", handle_handoff),
        )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("出现验证/弹窗", self.messages())
        self.assertIn("勿重复提交", self.messages())
        self.assertEqual(self.actions.count(("submit",)), 1)
        self.assertEqual(len(list((self.home / "taobao-once").iterdir())), 1)

    def test_post_submit_in_page_payment_modal_classified_as_cashier_and_keeps_browser_open(self):
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <p>支付方式：支付宝</p><p>实付款 ￥19.90</p>
            <div class="btn--pay" onclick="openCashier()">立即支付</div>
            <div id="cashierModal" role="dialog" class="cashier-modal" hidden>
              <p>支付宝收银台 扫码支付</p>
              <input id="payPwd" type="password" placeholder="支付密码">
              <button id="confirmPay" onclick="recordAction('user-confirm-pay')">立即付款</button>
            </div>
            <script>
            function openCashier() {
                recordAction('submit');
                document.querySelector('#cashierModal').hidden = false;
            }
            </script>"""

        def handle_cashier_handoff(page):
            self.browser_session.close.assert_not_called()
            self.assertEqual(self.actions, self.submitted)
            page.fill("#payPwd", "123456")
            page.click("#confirmPay")
            self.assertIn(("user-confirm-pay",), self.actions)
            self.scheduler.stop()

        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
            ("保留浏览器", handle_cashier_handoff),
        )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("支付/收银台", self.messages())
        self.assertNotIn("登录已失效", self.messages())
        self.assertIn("勿重复提交", self.messages())
        self.assertEqual(self.actions.count(("submit",)), 1)
        self.assertEqual(len(list((self.home / "taobao-once").iterdir())), 1)

    def test_post_submit_receipt_and_timeout_keep_browser_open(self):
        def close_on_receipt_handoff(page):
            self.browser_session.close.assert_not_called()
            self.assertEqual(self.actions, self.submitted)
            page.close()

        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
            ("保留浏览器", close_on_receipt_handoff),
        )
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, self.submitted)

        self.setUp()
        self.routes[ORDER] = self.routes[ORDER].replace(RECEIPT, "订单处理中")

        def stop_on_timeout_handoff(page):
            self.browser_session.close.assert_not_called()
            self.assertEqual(self.actions, self.submitted)
            self.scheduler.stop()

        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
            ("保留浏览器", stop_on_timeout_handoff),
        )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("结果待确认", self.messages())
        self.assertIn("勿重复提交", self.messages())
        self.assertEqual(self.actions, self.submitted)
        self.assertEqual(len(list((self.home / "taobao-once").iterdir())), 1)

    def test_post_checkout_challenge_stops_automation_and_keeps_browser_open(self):
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <h1>安全验证</h1><p>请完成滑块验证</p>
            <form id="capForm" onsubmit="event.preventDefault(); recordAction('user-cap')">
              <button type="submit" id="capBtn">验证通过</button>
            </form>
            <button id="submitOrder" onclick="recordAction('submit')">提交订单</button>"""

        def handle_checkout_challenge(page):
            self.browser_session.close.assert_not_called()
            self.assertEqual(self.actions, self.checkout)
            page.click("#capBtn")
            self.assertIn(("user-cap",), self.actions)
            page.close()

        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
            ("保留浏览器", handle_checkout_challenge),
        )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("结算后出现验证/弹窗", self.messages())
        self.assertEqual(self.actions.count(("submit",)), 0)
        self.assertEqual(self.actions[0], self.checkout[0])

    def test_long_countdown_silent_presync_updates_offset_without_clock_jump_halt(self):
        """长倒计时（>3分钟）在距开抢 60-105s 静默复校并平滑更新大偏移，不误触发时钟跳变中止，且不访问外网。"""
        from seckill.core.clock import SyncResult

        class OfflineRealClock(Clock):
            def __init__(self, start_dt):
                super().__init__()
                self.elapsed = 0.0
                self.start = start_dt
                self.probe_calls = 0

            def seconds_until(self, target):
                with self._lock:
                    offset = self._offset
                return (target - self.start).total_seconds() - self.elapsed - offset

            def pause(self, seconds):
                self.elapsed += seconds

            def probe_ntp(self, *args, **kwargs):
                self.probe_calls += 1
                # 模拟启动时未采信（0ms），临开抢复校发现 +2.5s 偏移（超过 1s 跳变阈值）且低延迟 24ms
                return SyncResult(True, 2500.0, "ntp.mock", 24.0, "NTP 校时成功", degraded=False)

        self.clock = OfflineRealClock(datetime(2026, 12, 28, 19, 55, 0, tzinfo=BEIJING))
        self.task.target_time = self.clock.start + timedelta(seconds=240)
        orig_pause = self.clock.pause

        def pause_with_thread_yield(checkout_self, seconds):
            orig_pause(seconds)
            if self.clock.probe_calls:
                import time as _t
                _t.sleep(0.005)

        with patch.object(ScheduledCheckout, "_pause", pause_with_thread_yield):
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
            )
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.clock.probe_calls, 1)
        self.assertAlmostEqual(self.clock.offset_ms, 2500.0, places=1)
        # 原目标 240s，复校 +2.5s 后应在 elapsed == 237.5s 到点触发
        self.assertAlmostEqual(self.clock.elapsed, 237.5, delta=0.5)
        self.assertNotIn("系统时间发生变化", self.messages())
        self.assertIn("ntp.mock", self.messages())
        self.assertEqual(self.actions, self.submitted)

    def test_long_countdown_silent_presync_ignores_high_rtt_degraded_sample(self):
        """临开抢静默复校遇高延迟降级样本时保留既有低延迟偏移，不阻塞、不污染时钟。"""
        from seckill.core.clock import SyncResult

        class OfflineRealClock(Clock):
            def __init__(self, start_dt):
                super().__init__()
                self.elapsed = 0.0
                self.start = start_dt
                self.probe_calls = 0
                self.apply_resync(SyncResult(True, 3.0, "ntp.good", 26.0, "ok"), prefer_better=False)

            def seconds_until(self, target):
                with self._lock:
                    offset = self._offset
                return (target - self.start).total_seconds() - self.elapsed - offset

            def pause(self, seconds):
                self.elapsed += seconds

            def probe_ntp(self, *args, **kwargs):
                self.probe_calls += 1
                return SyncResult(False, 0.0, "ntp.slow", 578.0, "网络高延迟", degraded=True)

        self.clock = OfflineRealClock(datetime(2026, 12, 28, 19, 55, 0, tzinfo=BEIJING))
        self.task.target_time = self.clock.start + timedelta(seconds=240)
        orig_pause = self.clock.pause

        def pause_with_thread_yield(checkout_self, seconds):
            orig_pause(seconds)
            if self.clock.probe_calls:
                import time as _t
                _t.sleep(0.005)

        with patch.object(ScheduledCheckout, "_pause", pause_with_thread_yield):
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
            )
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.clock.probe_calls, 1)
        self.assertAlmostEqual(self.clock.offset_ms, 3.0, places=1)
        self.assertEqual(self.clock.source, "ntp.good")
        self.assertEqual(self.actions, self.submitted)

    def test_order_page_delayed_dynamic_button_captured_well_under_500ms_step(self):
        """确认订单页延迟动态渲染「立即支付」按钮时，高频检测在几十毫秒内捕获（远低于旧 500ms 步长）。"""
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <h2>确认订单</h2><p>实付款 ￥19.90</p>
            <div id="mount"></div><section></section>
            <script>
            window.mountPayButton = () => {
                const btn = document.createElement('div');
                btn.className = 'btn--payNow';
                btn.textContent = '立即支付';
                btn.onclick = () => {
                    recordAction('submit');
                    document.querySelector('section').innerText = '""" + RECEIPT + """';
                };
                document.querySelector('#mount').appendChild(btn);
            };
            </script>"""
        orig_pause = self.clock.pause
        mounted = {"done": False, "at": 0.0}
        poll_steps = []

        def mount_after_80ms(checkout_self, seconds):
            if checkout_self.phase == "checkout":
                poll_steps.append(seconds)
            orig_pause(seconds)
            if checkout_self.phase == "checkout" and not mounted["done"] and self.clock.elapsed >= 20.08:
                mounted["done"] = True
                mounted["at"] = self.clock.elapsed
                checkout_self.page.evaluate("window.mountPayButton()")

        with patch.object(ScheduledCheckout, "_pause", mount_after_80ms):
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
            )
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, self.submitted)
        self.assertTrue(mounted["done"])
        # 验证关键窗口轮询步长为 20ms 级，且在按钮挂载后极短时间内捕获（远低于旧 500ms）
        self.assertTrue(poll_steps)
        self.assertTrue(all(step <= 0.025 for step in poll_steps), poll_steps)
        self.assertLessEqual(self.clock.elapsed - mounted["at"], 0.05)

    def test_order_page_realtime_delayed_render_and_merged_click_latency(self):
        """真实计时下：确认页延迟 80ms 渲染立即支付按钮，合并链路在远低于旧 ~690ms 的时间内完成定位并提交一次。"""
        import time as _t

        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <h2>确认订单</h2><p>实付款 ￥19.90</p>
            <div id="mount"></div><section></section>
            <script>
            setTimeout(() => {
                const btn = document.createElement('div');
                btn.className = 'btn--payNow';
                btn.textContent = '立即支付';
                btn.onclick = () => {
                    recordAction('submit');
                    document.querySelector('section').innerText = '""" + RECEIPT + """';
                };
                document.querySelector('#mount').appendChild(btn);
            }, 80);
            </script>"""
        orig_pause = self.clock.pause
        t_entered = [0.0]
        t_submitted = [0.0]

        def hybrid_pause(checkout_self, seconds):
            orig_pause(seconds)
            if checkout_self.phase == "checkout":
                checkout_self.page.wait_for_timeout(seconds * 1000)

        def on_event(event):
            if "已进入确认订单页" in event.message and not t_entered[0]:
                t_entered[0] = _t.monotonic()
            elif "已点击提交订单" in event.message and not t_submitted[0]:
                t_submitted[0] = _t.monotonic()

        self.bus.subscribe(on_event)
        with patch.object(ScheduledCheckout, "_pause", hybrid_pause):
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
            )
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, self.submitted)
        self.assertGreater(t_entered[0], 0.0)
        self.assertGreater(t_submitted[0], t_entered[0])
        elapsed_ms = (t_submitted[0] - t_entered[0]) * 1000
        # 80ms 渲染延迟 + 高频捕获 + 合并点击，应远低于旧版 565ms + 127ms = 692ms
        self.assertLess(elapsed_ms, 350.0, f"确认页捕获+点击耗时过长：{elapsed_ms:.1f}ms")

    def test_merged_hot_path_scrolls_below_fold_buttons_and_preserves_stage_logs(self):
        """合并链路下，位于视口下方的结算/立即支付按钮自动滚入并精准命中，且保留完整阶段日志。"""
        self.routes[CART] = self.routes[CART].replace(
            '<button id="checkout">结算</button>',
            '<div style="height:1400px"></div><button id="checkout">结算</button>',
        )
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <h2>确认订单</h2><p>实付款 ￥19.90</p>
            <div style="height:1400px"></div>
            <div class="btn--payNow" onclick="done()">立即支付</div>
            <section></section>
            <script>
            function done() {
                recordAction('submit');
                document.querySelector('section').innerText = '""" + RECEIPT + """';
            }
            </script>"""
        with patch("seckill.adapters.taobao_scheduled.logger.info") as info_log:
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
            )
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, self.submitted)
        logged = "\n".join(str(call.args[0]) for call in info_log.call_args_list)
        for marker in (
            "淘宝定时任务已到点，开始复核购物车",
            "淘宝到点复核购物车通过",
            "淘宝已点击结算按钮",
            "淘宝已进入确认订单页",
            "淘宝确认订单页已定位提交按钮",
            "淘宝已点击提交订单按钮",
        ):
            self.assertIn(marker, logged)

    def test_merged_hot_path_dry_run_delayed_button_zero_submit_and_gate_stays_locked(self):
        """演练模式下合并热路径同样快速捕获延迟按钮，不签发提交许可、零提交、不落盘。"""
        self.task.taobao_mode = "dry-run"
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <h2>确认订单</h2><p>实付款 ￥19.90</p>
            <div id="mount"></div>
            <script>
            window.mountPayButton = () => {
                const btn = document.createElement('div');
                btn.id = 'payBtn';
                btn.className = 'btn--payNow';
                btn.textContent = '立即支付';
                btn.onclick = () => recordAction('submit');
                document.querySelector('#mount').appendChild(btn);
            };
            </script>"""
        orig_pause = self.clock.pause
        mounted = {"done": False}

        def mount_after_60ms(checkout_self, seconds):
            orig_pause(seconds)
            if checkout_self.phase == "checkout" and not mounted["done"] and self.clock.elapsed >= 20.06:
                mounted["done"] = True
                checkout_self.page.evaluate("window.mountPayButton()")

        with patch.object(ScheduledCheckout, "_pause", mount_after_60ms):
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
            )
        self.assertEqual(status, TaskStatus.REHEARSED, self.messages())
        self.assertLessEqual(self.clock.elapsed, 20.10)
        self.page.click("#payBtn")
        self.assertEqual(self.actions, self.checkout)
        self.assertFalse(list(self.home.iterdir()))

    def test_post_submit_transient_congestion_clears_to_receipt_and_submits_once(self):
        """提交后闪现明确拥堵提示时不误判风控，保持观察并在提示消失后识别成功回执，全程仅提交一次。"""
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <p>支付方式：支付宝</p><p>实付款 ￥19.90</p>
            <div class="btn--pay" onclick="onSubmit()">立即支付</div>
            <div id="toast" hidden>网络拥堵，请稍后再试（敏感内部详情 XYZ999）</div>
            <section></section>
            <script>
            function onSubmit() {
                recordAction('submit');
                document.querySelector('#toast').hidden = false;
            }
            window.showReceipt = () => {
                document.querySelector('#toast').hidden = true;
                document.querySelector('section').innerText = '""" + RECEIPT + """';
            };
            </script>"""
        orig_pause = self.clock.pause
        cleared = {"done": False}

        def clear_after_two_polls(checkout_self, seconds):
            orig_pause(seconds)
            if checkout_self.phase == "result" and not cleared["done"] and self.clock.elapsed >= 20.5:
                cleared["done"] = True
                checkout_self.page.evaluate("window.showReceipt()")

        with patch.object(ScheduledCheckout, "_pause", clear_after_two_polls):
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
            )
        self.assertEqual(status, TaskStatus.SUCCEEDED, self.messages())
        self.assertEqual(self.actions, self.submitted)
        self.assertEqual(self.actions.count(("submit",)), 1)
        self.assertEqual(len(list((self.home / "taobao-once").iterdir())), 1)
        self.assertIn("明确拥堵提示", self.messages())
        self.assertIn("不自动重试提交", self.messages())
        self.assertNotIn("安全验证", self.messages())
        self.assertNotIn("XYZ999", self.messages())

    def test_post_submit_transient_retry_later_does_not_claim_risk_and_hands_off_to_cashier(self):
        """通用「请稍后再试」不据此断定风控或拥堵来源，随后出现收银台时不被提示遮蔽且立即人工接管。"""
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <p>支付方式：支付宝</p><p>实付款 ￥19.90</p>
            <div class="btn--pay" onclick="onSubmit()">立即支付</div>
            <div id="toast" hidden>请稍后再试</div>
            <div id="cashier" role="dialog" class="cashier-modal" hidden>
              <p>支付宝收银台 扫码支付</p>
              <button id="manualPay" onclick="recordAction('user-pay')">立即付款</button>
            </div>
            <script>
            function onSubmit() {
                recordAction('submit');
                document.querySelector('#toast').hidden = false;
            }
            window.openCashier = () => {
                document.querySelector('#cashier').hidden = false;
            };
            </script>"""
        orig_pause = self.clock.pause
        opened = {"done": False}

        def open_cashier_while_toast_present(checkout_self, seconds):
            orig_pause(seconds)
            if checkout_self.phase == "result" and not opened["done"] and self.clock.elapsed >= 20.25:
                opened["done"] = True
                checkout_self.page.evaluate("window.openCashier()")

        def handle_handoff(page):
            self.browser_session.close.assert_not_called()
            page.click("#manualPay")
            self.assertIn(("user-pay",), self.actions)
            self.scheduler.stop("ui-stop")

        with patch.object(ScheduledCheckout, "_pause", open_cashier_while_toast_present):
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
                ("保留浏览器", handle_handoff),
            )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("通用稍后重试提示（不据此断定风控或拥堵来源）", self.messages())
        self.assertNotIn("明确拥堵提示", self.messages())
        self.assertNotIn("安全验证", self.messages())
        self.assertIn("支付/收银台", self.messages())
        self.assertIn("界面停止按钮", self.messages())
        self.assertEqual(self.actions.count(("submit",)), 1)
        self.assertEqual(len(list((self.home / "taobao-once").iterdir())), 1)

    def test_post_submit_transient_busy_then_explicit_failure_not_masked(self):
        """系统繁忙后转为明确失败（含「请稍后再试」后缀）时不被短暂提示遮蔽，保窗人工接管且只提交一次。"""
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <p>支付方式：支付宝</p><p>实付款 ￥19.90</p>
            <div class="btn--pay" onclick="onSubmit()">立即支付</div>
            <div id="msg"></div>
            <script>
            function onSubmit() {
                recordAction('submit');
                document.querySelector('#msg').innerText = '系统繁忙，请稍后再试';
            }
            window.showFail = () => {
                document.querySelector('#msg').innerText = '下单失败，请稍后再试';
            };
            </script>"""
        orig_pause = self.clock.pause
        failed = {"done": False}

        def show_failure_later(checkout_self, seconds):
            orig_pause(seconds)
            if checkout_self.phase == "result" and not failed["done"] and self.clock.elapsed >= 20.25:
                failed["done"] = True
                checkout_self.page.evaluate("window.showFail()")

        with patch.object(ScheduledCheckout, "_pause", show_failure_later):
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
            )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("系统或网络繁忙提示", self.messages())
        self.assertIn("命中下单失败文案", self.messages())
        self.assertIn("保留浏览器", self.messages())
        self.assertIn("勿重复提交", self.messages())
        self.assertEqual(self.actions, self.submitted)
        self.assertEqual(len(list((self.home / "taobao-once").iterdir())), 1)

    def test_post_submit_persistent_congestion_and_vanished_rate_limit_timeout_keep_browser_open(self):
        """持续拥堵超时及瞬时限流提示消失后超时，均准确说明原因并保窗交还用户，严禁重复提交。"""
        # 1. 持续拥堵直至等待时限结束
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <p>支付方式：支付宝</p><p>实付款 ￥19.90</p>
            <div class="btn--pay" onclick="onSubmit()">立即支付</div>
            <div id="toast" hidden>前方拥挤，网络拥堵</div>
            <script>
            function onSubmit() {
                recordAction('submit');
                document.querySelector('#toast').hidden = false;
            }
            </script>"""
        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
        )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("持续出现明确拥堵提示", self.messages())
        self.assertIn("尚未确认订单", self.messages())
        self.assertIn("保留浏览器", self.messages())
        self.assertIn("勿重复提交", self.messages())
        self.assertEqual(self.actions, self.submitted)
        self.assertEqual(len(list((self.home / "taobao-once").iterdir())), 1)

        # 2. 瞬时访问频繁/限流提示消失后仍无回执，直至等待时限结束
        self.setUp()
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <p>支付方式：支付宝</p><p>实付款 ￥19.90</p>
            <div class="btn--pay" onclick="onSubmit()">立即支付</div>
            <div id="toast" hidden>访问过于频繁，请稍后再试</div>
            <script>
            function onSubmit() {
                recordAction('submit');
                document.querySelector('#toast').hidden = false;
            }
            window.clearToast = () => { document.querySelector('#toast').hidden = true; };
            </script>"""
        orig_pause = self.clock.pause
        cleared = {"done": False}

        def vanish_rate_limit(checkout_self, seconds):
            orig_pause(seconds)
            if checkout_self.phase == "result" and not cleared["done"] and self.clock.elapsed >= 20.5:
                cleared["done"] = True
                checkout_self.page.evaluate("window.clearToast()")

        with patch.object(ScheduledCheckout, "_pause", vanish_rate_limit):
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
            )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("曾出现短暂访问频繁或限流提示", self.messages())
        self.assertIn("结果待确认", self.messages())
        self.assertIn("保留浏览器", self.messages())
        self.assertEqual(self.actions, self.submitted)
        self.assertEqual(len(list((self.home / "taobao-once").iterdir())), 1)

    def test_post_submit_congestion_overlaid_with_real_verification_hands_off_immediately(self):
        """拥堵提示与真正安全验证控件叠加出现时，验证优先级更高并立即解除门控交还人工。"""
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <p>支付方式：支付宝</p><p>实付款 ￥19.90</p>
            <div class="btn--pay" onclick="onSubmit()">立即支付</div>
            <div id="overlay" hidden>
              <p>网络拥堵，请稍后再试</p>
              <div id="nocaptcha" style="width:120px;height:40px">
                <button id="solveCap" onclick="recordAction('user-solve')">完成滑块</button>
              </div>
            </div>
            <script>
            function onSubmit() {
                recordAction('submit');
                document.querySelector('#overlay').hidden = false;
            }
            </script>"""

        def handle_overlay(page):
            self.browser_session.close.assert_not_called()
            page.click("#solveCap")
            self.assertIn(("user-solve",), self.actions)
            self.scheduler.stop("ui-close")

        status = self.drive(
            ("标签页读取商品", self.select),
            ("确认任务明细", self.authorize_default_address),
            ("保留浏览器", handle_overlay),
        )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertIn("出现验证/弹窗", self.messages())
        self.assertIn("命中可见验证控件", self.messages())
        self.assertIn("关闭主窗口", self.messages())
        self.assertEqual(self.actions.count(("submit",)), 1)
        self.assertEqual(len(list((self.home / "taobao-once").iterdir())), 1)

    def test_post_submit_hold_logs_stop_reason_host_transition_and_local_click_distinction(self):
        """保窗接管期间只读记录页域切换与停止来源，日志准确区分本地放行点击与订单确认。"""
        cashier = "https://cashier.alipay.com/pay"
        self.routes[cashier] = "<!doctype html><meta charset=utf-8><h1>支付宝收银台</h1>"
        self.routes[ORDER] = """<!doctype html><meta charset=utf-8>
            <p>支付方式：支付宝</p><p>实付款 ￥19.90</p>
            <div class="btn--pay" onclick="onSubmit()">立即支付</div>
            <div id="cap" hidden><p>请完成安全验证</p></div>
            <script>
            function onSubmit() {
                recordAction('submit');
                document.querySelector('#cap').hidden = false;
            }
            </script>"""
        def hold_then_stop(page):
            page.goto(cashier)

        orig_hold_pause = ScheduledCheckout._hold_pause

        def stop_after_observe(checkout_self, seconds):
            self.scheduler.stop("ui-stop")
            orig_hold_pause(checkout_self, 0.01)

        with patch("seckill.adapters.taobao_scheduled.logger.info") as info_log, \
                patch.object(ScheduledCheckout, "_hold_pause", stop_after_observe):
            status = self.drive(
                ("标签页读取商品", self.select),
                ("确认任务明细", self.authorize_default_address),
                ("保留浏览器", hold_then_stop),
            )
        self.assertEqual(status, TaskStatus.FAILED, self.messages())
        self.assertEqual(self.actions, self.submitted)
        rendered_logs = "\n".join(
            call.args[0] % call.args[1:] if len(call.args) > 1 else str(call.args[0])
            for call in info_log.call_args_list
        )
        self.assertIn("本地放行点击 accepted=submit，尚未确认订单", rendered_logs)
        self.assertIn("原因 命中安全验证文案", rendered_logs)
        self.assertIn("收到停止指令（来源 界面停止按钮）", rendered_logs)
        self.assertIn("浏览器保留期间页域变化：订单页 -> 收银台", rendered_logs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
