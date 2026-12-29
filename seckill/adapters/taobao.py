"""淘宝购物车入口与默认手动流程。定时任务复用页面状态和结果识别。"""
from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlsplit

from ..core.events import EventKind
from ..core.models import OrderResult, SeckillTask
from ..utils.paths import resource_dir
from .base import BaseAdapter, StepInterrupted

_CART = "cart.taobao.com"
_ORDERS = {
    "buy.taobao.com", "buy.tmall.com", "trade.taobao.com", "trade.tmall.com",
    "buyertrade.taobao.com",
}
_LOGIN = {"login.taobao.com", "login.tmall.com", "passport.taobao.com"}
_UNCERTAIN = "下单结果未确认。请先在「我的淘宝」核对订单，勿重复提交。"


def _host(url: str) -> str:
    try:
        parts = urlsplit(url)
        if parts.scheme == "https" and not parts.username and not parts.password:
            return parts.netloc.lower()
    except ValueError:
        pass
    return ""


def _install_script(context: Any, scheduled: str = "null") -> None:
    source = (resource_dir() / "config/platforms/taobao.js").read_text(encoding="utf-8")
    context.add_init_script(script=f"{source}({scheduled});")


class TaobaoAdapter(BaseAdapter):
    platform_id = "taobao"
    name = "淘宝"

    def match(self, url: str) -> bool:
        return _host(url) in self.meta["match"]

    @staticmethod
    def is_cart(url: str) -> bool:
        return _host(url) == _CART

    def is_logged_in(self, page: Any) -> bool:
        if _host(page.url) not in {*self.meta["match"], "www.taobao.com"}:
            return False
        return page.evaluate("""() => {
            const text = document.body?.innerText || '';
            return !/请登录|请先登录|扫码登录|密码登录|安全验证/.test(text) &&
                (text.includes('退出登录') ||
                 !!document.querySelector('.site-nav-login-info-nick')?.getClientRects().length);
        }""")

    def login(self, session: Any, timeout: int | None = None) -> bool:
        """供校准工具单独调用。主流程直接等待用户完成官网跳转。"""
        page = session.page
        page.goto(self.login_cfg["url"], wait_until="domcontentloaded")
        self.bus.emit(EventKind.QRCODE, "请在淘宝页面完成登录或验证", "warning")
        deadline = time.monotonic() + (timeout or self.login_cfg["timeout"])
        while time.monotonic() < deadline:
            self._check_stop()
            if self.is_logged_in(page):
                return True
            page.wait_for_timeout(500)
        return False

    def checkout(self, session: Any, task: SeckillTask) -> OrderResult:
        if task.taobao_mode != "manual" or task.headless or not self.match(task.url):
            return OrderResult(False, "dom", "请在可见浏览器中使用淘宝购物车或商品的 HTTPS 链接")
        return _CartCheckout(self, session.page).run(task)


class _CartCheckout:
    """每个任务只允许一个活动标签页通过一次结算、一次人工提交。"""

    def __init__(self, adapter: TaobaoAdapter, page: Any) -> None:
        self.adapter = adapter
        self.bus = adapter.bus
        self.page = page
        self.phase = "start"
        self.last_hint = ""
        self.returned_to_cart = False

    def _hint(self, message: str) -> None:
        if self.last_hint != message:
            self.bus.log(message)
            self.last_hint = message

    def _action(self, source: dict, action: str) -> None:
        if (
            source["page"] != self.page
            or source["frame"] != self.page.main_frame
            or _host(source["frame"].url) not in {_CART, *_ORDERS}
        ):
            return
        if action == "checkout" and self.phase == "cart":
            self.phase = "checkout"
            self._hint("正在等待淘宝确认订单页，请勿重复结算")
        elif action == "submit" and self.phase == "review":
            self.phase = "result"
            self._hint("已检测到提交操作，等待订单凭据。请勿重复提交，支付由您自行完成。")
        elif action == "stock":
            self._hint("所选商品已失效或库存不足，请取消勾选")
        elif action == "reselect":
            self._hint("已拦截结算。请取消全部预选，逐行核对规格和数量后重新勾选，勿点全选。")
        elif action == "changed" and self.phase == "review":
            self._hint("已拦截提交。金额已变化，请重新核对订单和实付金额，确认后再操作。")
        elif action == "invalid" and self.phase != "result":
            self._hint("操作已拦截。请检查页面、登录状态和已选商品，等待当前步骤就绪。")

    def _status_info(self) -> dict[str, Any]:
        host = _host(self.page.url)
        if not host:
            return {"state": "unknown", "reason": "unknown", "formSubmitted": False}
        if any(marker in self.page.url for marker in self.adapter.meta["block_markers"]):
            return {"state": "challenge", "reason": "url-marker", "formSubmitted": False}
        if host in _LOGIN:
            return {"state": "login", "reason": "login-host", "formSubmitted": False}
        if host in {"cashier.alipay.com", "excashier.alipay.com", "pay.taobao.com"}:
            return {"state": "cashier", "reason": "cashier-host", "formSubmitted": False}
        if host == _CART or host in _ORDERS:
            raw = self.page.evaluate(
                "phase => window.secKillStatusInfo?.(phase) || "
                "{state: window.secKillStatus?.(phase) || 'loading', reason: 'loading', formSubmitted: false}",
                self.phase,
            )
            if isinstance(raw, dict):
                return {
                    "state": raw.get("state") if isinstance(raw.get("state"), str) else "loading",
                    "reason": raw.get("reason") if isinstance(raw.get("reason"), str) else "unknown",
                    "formSubmitted": bool(raw.get("formSubmitted")),
                }
            return {"state": "loading", "reason": "loading", "formSubmitted": False}
        if self.phase == "start" and host in self.adapter.meta["match"]:
            return {"state": "product", "reason": "none", "formSubmitted": False}
        if host == "www.taobao.com" and not self.returned_to_cart and self.adapter.is_logged_in(self.page):
            return {"state": "home", "reason": "none", "formSubmitted": False}
        return {"state": "unknown", "reason": "unknown", "formSubmitted": False}

    def _status(self) -> str:
        return self._status_info()["state"]

    def _follow_popup(self) -> bool:
        if self.phase == "start":
            allowed = {_CART, *_LOGIN}
        elif self.phase == "checkout":
            allowed = _ORDERS
        else:
            return False
        for page in self.page.context.pages:
            if page != self.page and _host(page.url) in allowed and page.opener() == self.page:
                self.page = page
                return True
        if self.phase == "checkout" and _host(self.page.url) not in _ORDERS:
            order_pages = [p for p in self.page.context.pages if p != self.page and _host(p.url) in _ORDERS]
            if len(order_pages) == 1:
                self.page = order_pages[0]
                return True
        return False

    def _advance(self, status: str) -> OrderResult | None:
        if self.phase == "result":
            if status == "receipt":
                return OrderResult(True, "dom", "淘宝已显示下单成功和订单号，请在淘宝自行核对并付款")
            if status == "cashier":
                self._hint("已进入收银台，请在淘宝中自行核对订单和支付状态，勿重复提交。")
            if status == "challenge":
                self._hint("提交后出现安全验证，请在官网处理并核对订单，勿重复提交。")
            if status == "busy":
                self._hint("提交后页面出现拥堵/繁忙或稍后重试提示，请观察页面结果，勿重复提交。")
            if status in {"failed", "stock", "login"}:
                return OrderResult(False, "dom", "提交后页面提示异常。" + _UNCERTAIN)
            return None
        if status == "challenge":
            self._hint("页面需要安全验证，请您在官方页面处理")
        elif status == "busy":
            self._hint("页面出现拥堵/繁忙或稍后重试提示，请等待页面恢复后操作")
        elif status == "login":
            if self.phase != "start":
                return OrderResult(False, "dom", "登录已失效，请重新登录并重新核对购物车")
            self._hint("请在淘宝页面登录或扫码，登录后进入购物车")
        elif status == "home" and self.phase == "start":
            self.returned_to_cart = True
            self.page.goto(self.adapter.meta["home"], wait_until="commit", timeout=10_000)
        elif status == "product":
            self._hint("请自行选择规格、数量并加购，然后从官网进入购物车")
        elif status == "empty":
            return OrderResult(False, "dom", "购物车为空，请先在淘宝加购")
        elif status == "stock":
            return OrderResult(False, "dom", "商品已失效、库存不足或无法配送，请检查购物车")
        elif status == "cart" and self.phase == "start":
            self.phase = "cart"
            self.bus.emit(EventKind.SESSION, "淘宝购物车已就绪")
            self._hint("取消预选，核对商品、规格和数量，逐行勾选后点击官网「结算」。")
        elif status == "review" and self.phase == "checkout":
            self.phase = "review"
            self._hint("请逐项核对商品、规格、数量、收货地址和实付金额。确认购买才在官网点一次「提交订单」。")
        elif status == "changed" and self.phase == "review":
            self._hint("订单金额已变化，请重新核对订单和实付金额。")
        return None

    def run(self, task: SeckillTask) -> OrderResult:
        from playwright.sync_api import Error, TimeoutError

        context = self.page.context
        context.expose_binding("secKillAction", self._action)
        _install_script(context)
        deadline = time.monotonic() + task.timeout_seconds
        target = self.adapter.meta["home"] if _host(task.url) == _CART else task.url
        try:
            self.adapter._check_stop()
            self.page.goto(target, wait_until="commit", timeout=min(45, task.timeout_seconds) * 1000)
            while time.monotonic() < deadline:
                self.adapter._check_stop()
                self._follow_popup()
                if self.page.is_closed():
                    break
                try:
                    status = self._status()
                except Error:  # 页面跳转时旧文档的执行上下文会失效
                    status = "loading"
                result = self._advance(status)
                if result:
                    return result
                self.page.wait_for_timeout(350)
        except StepInterrupted:
            if self.phase != "result":
                raise
        except TimeoutError:
            return OrderResult(False, "dom", "淘宝页面加载超时，请检查网络或登录状态")
        except Error:
            if self.phase != "result":
                return OrderResult(False, "dom", "淘宝窗口已关闭或页面加载失败，流程结束")

        if self.phase == "result":
            return OrderResult(False, "dom", _UNCERTAIN)
        return OrderResult(False, "dom", "操作超时或页面结构变化，未确认下单。请核对淘宝页面。")
