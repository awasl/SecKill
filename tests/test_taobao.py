"""淘宝离线回归。全新上下文断网，路由只返回合成页面，手势仅作用于夹具。"""
from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from playwright.sync_api import sync_playwright

from main import build_parser
from seckill.adapters.registry import detect, load_adapters
from seckill.cli import run_cli
from seckill.core.clock import Clock
from seckill.core.events import EventBus, EventKind
from seckill.core.models import SeckillTask, TaskStatus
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


class CartTest(unittest.TestCase):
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
        scheduler = SeckillScheduler(self.task, self.adapter, SimpleNamespace(dir=None), self.bus, Clock())
        errors = []

        def user(event):
            if pending and pending[0][0] in event.message:
                _, step = pending.pop(0)
                try:
                    step(self.context.pages[-1])
                except Exception as exc:
                    errors.append(exc)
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
        return scheduler.status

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
