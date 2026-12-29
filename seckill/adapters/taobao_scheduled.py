"""淘宝定时任务。授权只在内存中生效，任务不恢复、不重试。"""
from __future__ import annotations

import contextlib
import secrets
import threading
import time
from math import ceil
from time import monotonic
from typing import Any, Callable

from playwright.sync_api import Error, TimeoutError

from ..core.clock import Clock
from ..core.events import EventKind
from ..core.models import BEIJING, OrderResult, SeckillTask, TaskStatus, parse_limit
from ..utils.logger import get_logger
from ..utils.paths import data_dir, resource_dir
from .base import StepInterrupted
from .taobao import _CartCheckout, _host, _install_script, _LOGIN, _ORDERS, _UNCERTAIN, TaobaoAdapter

logger = get_logger(__name__)
_RESOURCES = resource_dir() / "config/platforms"
_LATE_SECONDS = 2
_REVIEW_WAIT_MAX = 25
_PRESYNC_MIN_COUNTDOWN = 180.0
_PRESYNC_WINDOW_MIN = 60.0
_PRESYNC_WINDOW_MAX = 105.0
_PRESALE_POLL_INTERVAL = 0.025
_REVIEW_FAST_WINDOW = 4.0
_REVIEW_FAST_INTERVAL = 0.02
_REVIEW_MED_WINDOW = 8.0
_REVIEW_SLOW_WINDOW = 12.0
_RECEIPT_POLL_INTERVAL = 0.25
_CASHIER_HOSTS = {"cashier.alipay.com", "excashier.alipay.com", "pay.taobao.com"}
_STATUS_REASON_LABELS = {
    "url-marker": "URL 命中验证特征",
    "captcha-dom": "命中可见验证控件",
    "verify-text": "命中安全验证文案",
    "congestion-text": "明确拥堵提示",
    "busy-text": "系统或网络繁忙提示",
    "rate-limit-text": "访问频繁或限流提示",
    "retry-later-text": "通用稍后重试提示（不据此断定风控或拥堵来源）",
    "cashier-host": "跳转支付收银台域名",
    "cashier-frame": "出现支付收银台框架",
    "cashier-modal": "出现支付收银台弹窗",
    "cashier-screen": "命中收银台页面文案",
    "login-host": "跳转登录页域名",
    "login-dom": "出现登录框或密码输入",
    "login-text": "命中登录失效文案",
    "order-failed-text": "命中下单失败文案",
    "unavailable-text": "命中失效或无货文案",
    "order-receipt": "命中下单成功回执与订单号",
    "awaiting-result": "等待回执",
    "loading": "页面加载中",
    "unknown": "状态未明",
}
_SAFE_STATE_LABELS = {
    "cart": "购物车",
    "loading": "加载中",
    "unknown": "等待结果",
    "review": "确认订单页就绪",
    "busy": "短暂提示",
    "challenge": "安全验证",
    "cashier": "支付/收银台",
    "receipt": "订单回执",
    "failed": "下单失败",
    "stock": "失效/无货",
    "login": "登录失效",
    "product": "商品页",
    "home": "首页",
}
_STOP_REASON_LABELS = {
    "ui-stop": "界面停止按钮",
    "ui-close": "关闭主窗口",
    "sigint": "终端中断信号",
    "manual": "外部停止调用",
}


def _reason_label(reason: Any) -> str:
    if isinstance(reason, str) and reason in _STATUS_REASON_LABELS:
        return _STATUS_REASON_LABELS[reason]
    return "状态未明"


def _safe_state_label(state: Any) -> str:
    if isinstance(state, str) and state in _SAFE_STATE_LABELS:
        return _SAFE_STATE_LABELS[state]
    return "其他状态"


def _stop_reason_label(reason: Any) -> str:
    if isinstance(reason, str) and reason in _STOP_REASON_LABELS:
        return _STOP_REASON_LABELS[reason]
    return "外部停止调用"


def _host_label(adapter: TaobaoAdapter, url: str) -> str:
    host = _host(url)
    if adapter.is_cart(url):
        return "购物车"
    if host in _ORDERS:
        return "订单页"
    if host in _CASHIER_HOSTS:
        return "收银台"
    if host in _LOGIN:
        return "登录页"
    return "其他页"


def _review_poll_interval(elapsed: float) -> float:
    """点击结算后前 4 秒高频轻量检测（20ms），之后温和回落以兼顾速度与 CPU。"""
    if elapsed < _REVIEW_FAST_WINDOW:
        return _REVIEW_FAST_INTERVAL
    if elapsed < _REVIEW_MED_WINDOW:
        return 0.1
    if elapsed < _REVIEW_SLOW_WINDOW:
        return 0.3
    return 0.5
_REVIEW_MISSING_LABELS = {
    "body": "页面正文",
    "amount": "实付款",
    "header": "订单确认标题或收货地址区",
    "item": "商品明细",
    "submit": "提交订单文案",
}
_CART_ERRORS = {
    "unselected": "尚未勾选商品，请在购物车逐行勾选",
    "unknown-row": "存在无法核对的选中项，请取消预选并逐行勾选",
    "unavailable": "所选商品已失效或库存不足，请取消勾选",
    "item": "商品行信息不完整或有歧义",
    "incomplete-at-click": "勾选时商品信息尚未就绪，请等页面加载完成后取消勾选并重新勾选",
    "reselect": "未识别到本次逐行勾选，可能是预选、全选或商品行已刷新，请取消后逐行重新勾选",
    "quantity-changed": "勾选后实际购买数量已变化，请核对件数后重新勾选",
    "item-changed": "勾选后商品、SKU、标题或规格已变化，请核对后重新勾选",
    "count": "已选行数与官网汇总不符或汇总缺失，请检查其他已选商品",
    "checkout-missing": "未找到购物车结算按钮，请检查页面是否加载完整或布局是否变化",
    "checkout-disabled": "找到购物车结算按钮但当前不可点击，请检查商品状态或等待开售",
    "checkout-ambiguous": "购物车存在多个结算按钮候选，无法唯一确认，请检查购物车",
    "checkout": "结算按钮缺失、不可用或有歧义，请检查购物车",
    "duplicate": "同一 SKU 存在重复商品行，请只保留一行勾选",
    "changed": "核对后选择已变化",
}
_CHECKOUT_STATES = {
    "ready": "可用",
    "missing": "缺失",
    "disabled": "不可用",
    "ambiguous": "歧义",
}
_CHECKOUT_SOURCES = {
    "id": "固定 ID",
    "semantic": "语义按钮",
    "class": "按钮类名",
    "clickable": "可点击文本",
    "text": "纯文案节点",
    "mixed": "多种来源",
    "none": "无",
}
_CHECKOUT_REASONS = {
    "none": "可点击",
    "not-found": "未命中按钮选择器",
    "multiple": "存在多个可见候选",
    "cashier-blocked": "命中收银台或支付弹窗排除规则",
    "not-on-sale": "未开售或倒计时暂不可点",
    "native-disabled": "原生禁用属性",
    "aria-disabled": "aria-disabled 禁用",
    "disabled-attr": "disabled 属性禁用",
    "disabled-class": "禁用样式类",
    "pointer-events": "禁止指针点击",
    "not-allowed": "不可点击光标",
}


def _button_diagnostic(info: Any, label: str = "结算按钮", include_context: bool = False) -> str:
    """只显示预定义的按钮状态、来源、候选数和禁用原因，不回显页面内容。"""
    if not isinstance(info, dict):
        return ""
    state = info.get("state")
    source = info.get("source")
    count = info.get("count")
    reason = info.get("reason")
    if (
        not isinstance(state, str) or state not in _CHECKOUT_STATES
        or not isinstance(source, str) or source not in _CHECKOUT_SOURCES
        or not isinstance(reason, str) or reason not in _CHECKOUT_REASONS
        or type(count) is not int or count < 0
    ):
        return ""
    shown_count = count if count < 10 else "10+"
    parts = [f"来源 {_CHECKOUT_SOURCES[source]}", f"候选数 {shown_count}"]
    if state != "ready":
        reason_text = _CHECKOUT_REASONS[reason]
        if reason == "not-found":
            reason_text = f"未命中{label}选择器"
        parts.append(f"原因 {reason_text}")
    if include_context:
        iframes = info.get("iframes")
        shadows = info.get("shadows")
        cashier_blocked = info.get("cashierBlocked")
        if type(iframes) is int and iframes >= 0:
            parts.append(f"同源框架 {iframes if iframes < 10 else '10+'}")
        if type(shadows) is int and shadows >= 0:
            parts.append(f"影子根 {shadows if shadows < 10 else '10+'}")
        if isinstance(cashier_blocked, bool):
            parts.append(f"收银台排除 {'是' if cashier_blocked else '否'}")
        if state == "missing":
            kw_count = info.get("keywordCount")
            tag_counts = info.get("tagCounts")
            if type(kw_count) is int and kw_count >= 0:
                shown_kw = kw_count if kw_count < 10 else "10+"
                tags_summary = ""
                if isinstance(tag_counts, dict):
                    valid_tags = [
                        f"{t}:{v if v < 10 else '10+'}"
                        for t in ("button", "a", "div", "span", "input", "other")
                        if type((v := tag_counts.get(t))) is int and v > 0
                    ]
                    if valid_tags:
                        tags_summary = f"({'/'.join(valid_tags)})"
                parts.append(f"关键词节点 {shown_kw}{tags_summary}")
    return f"{label} {_CHECKOUT_STATES[state]}（{'，'.join(parts)}）"


def _checkout_diagnostic(info: Any) -> str:
    return _button_diagnostic(info, label="结算按钮", include_context=False)


def _field_diagnostic(fields: Any) -> str:
    """只显示预定义的字段状态、来源和候选数，不回显页面内容。"""
    names = {"id": "商品 ID", "sku": "SKU", "title": "标题", "variant": "规格", "quantity": "数量"}
    states = {"ok": "正常", "missing": "缺失", "conflict": "冲突", "invalid": "无效"}
    sources = {
        "link": "链接", "attribute": "行属性", "both": "链接和行属性",
        "input": "输入框", "text": "文本", "link-text": "链接和文本",
    }
    if not isinstance(fields, dict):
        return ""
    details = []
    for key, name in names.items():
        field = fields.get(key)
        if not isinstance(field, dict):
            return ""
        state, source, count = field.get("state"), field.get("source"), field.get("count")
        if not isinstance(state, str) or state not in states or not isinstance(source, str) or source not in sources:
            return ""
        if type(count) is not int or count < 0:
            return ""
        origin = f"（{sources[source]} {count if count < 10 else '10+'}）" if count else ""
        details.append(f"{name} {states[state]}{origin}")
    hint = ""
    if fields["quantity"]["state"] == "missing":
        hint = "。未找到实际购买数量，限购提示仅表示上限"
    return hint + "。本机诊断（首个异常行）" + "，".join(details)


class _Halt(Exception):
    """只携带可在日志中显示的固定提示。"""


class _CartReadError(_Halt):
    """仅在首次核对前允许本人修正选择后重读。"""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


class _ManualHandoff(Exception):
    """停止自动化并保留浏览器交由本人接管。"""

    def __init__(self, result: OrderResult, phase_message: str, log_message: str) -> None:
        super().__init__(log_message)
        self.result = result
        self.phase_message = phase_message
        self.log_message = log_message


class ScheduledCheckout(_CartCheckout):
    def __init__(self, adapter: TaobaoAdapter, page: Any, task: SeckillTask, clock: Clock,
                 phase: Callable[[TaskStatus, str], None]) -> None:
        super().__init__(adapter, page)
        if task.validate() or task.taobao_mode not in {"dry-run", "auto"} or not adapter.is_cart(task.url):
            raise ValueError("淘宝定时任务参数无效")
        self.auto = task.taobao_mode == "auto"
        self.target = task.target_time.astimezone(BEIJING)
        self.limit = task.limit_cents
        self.timeout = task.timeout_seconds
        self.clock = clock
        self.set_phase = phase
        self.key = secrets.token_hex(24)
        self.panel = None
        self.accepted = ""
        self.started = monotonic()
        self.last_tick = self.started
        self.initial_remaining = self.clock.seconds_until(self.target)
        self.deadline = self.started + self.timeout
        self._last_result_busy_reason = ""
        self._seen_result_busy_reasons: list[str] = []
        self._result_busy_cleared = False

    def _pause(self, seconds: float) -> None:
        self.page.wait_for_timeout(seconds * 1000)

    def _hold_pause(self, seconds: float) -> None:
        pages = [p for p in self.page.context.pages if not p.is_closed()]
        if pages:
            pages[0].wait_for_timeout(seconds * 1000)
        else:
            time.sleep(seconds)

    def _release_browser_control(self) -> None:
        """解除页面点击/表单门控并关闭核对辅助页，将浏览器完整交还本人操作。"""
        context = self.page.context
        with contextlib.suppress(Error):
            context.add_init_script(script="window.__secKillReleased = true;")
        with contextlib.suppress(Error):
            for page in list(context.pages):
                if page.is_closed() or page == self.panel:
                    continue
                for frame in list(page.frames):
                    with contextlib.suppress(Error):
                        frame.evaluate(
                            "token => { window.__secKillReleased = true; window.secKillRelease?.(token); }",
                            self.key,
                        )
        if self.panel is not None:
            with contextlib.suppress(Error):
                if not self.panel.is_closed():
                    self.panel.close()
            self.panel = None
        with contextlib.suppress(Error):
            if not self.page.is_closed():
                self.page.bring_to_front()

    def _is_stopped(self) -> bool:
        try:
            self.adapter._check_stop()
        except StepInterrupted:
            return True
        return False

    def _hold_browser_for_user(self, phase_message: str, log_message: str) -> None:
        """停止全部自动化操作并保持浏览器打开，直至本人关闭浏览器或点击停止。"""
        self._release_browser_control()
        last_host = ""
        with contextlib.suppress(Error):
            if not self.page.is_closed():
                last_host = _host_label(self.adapter, self.page.url)
        logger.info("%s", log_message)
        self.set_phase(TaskStatus.FIRING, phase_message)
        self.bus.log(log_message, "warning")
        context = self.page.context
        while True:
            if self._is_stopped():
                stop_label = _stop_reason_label(self.adapter.stop_reason())
                logger.info("收到停止指令（来源 %s），结束浏览器保留并收尾", stop_label)
                return
            try:
                open_pages = [p for p in context.pages if not p.is_closed() and p != self.panel]
            except Error:
                logger.info("浏览器已关闭，结束保留等待")
                return
            if not open_pages:
                logger.info("浏览器页面已全部关闭，结束保留等待")
                return
            with contextlib.suppress(Error):
                active = self.page if not self.page.is_closed() else open_pages[-1]
                cur_host = _host_label(self.adapter, active.url)
                if cur_host != last_host:
                    if last_host:
                        logger.info("浏览器保留期间页域变化：%s -> %s", last_host, cur_host)
                    last_host = cur_host
            try:
                self._hold_pause(0.3)
            except Error:
                logger.info("浏览器已关闭，结束保留等待")
                return

    def _tick(self) -> float:
        self.adapter._check_stop()
        now = monotonic()
        gap = now - self.last_tick
        self.last_tick = now
        remaining = self.clock.seconds_until(self.target)
        if abs(self.initial_remaining - remaining - (now - self.started)) > 1:
            raise _Halt("系统时间发生变化或电脑休眠，定时任务已停止")
        if self.phase in {"start", "cart"} and remaining <= 0:
            raise _Halt("已过目标时间，未能提前完成授权")
        if self.phase in {"waiting", "checkout"} and remaining <= 0 and (
            gap > _LATE_SECONDS or (not self.accepted and remaining < -_LATE_SECONDS)
        ):
            raise _Halt("已错过目标时间，停止执行")
        if now >= self.deadline:
            if self.phase in {"start", "cart"}:
                raise _Halt("登录、选品或授权超时，未结算，请重新开始任务")
            raise _Halt("操作超时或页面结构变化，定时任务已停止")
        return remaining

    def _decision(self, countdown: int | None = None) -> dict:
        if self.panel.is_closed() or self.panel.url != "about:blank":
            raise StepInterrupted("已关闭本机核对页")
        prepare = None
        if self.phase == "cart":
            prepare = ceil(min(self.deadline - monotonic(), self.clock.seconds_until(self.target)))
        result = self.panel.evaluate("poll", {"prepare": prepare, "countdown": countdown})
        if result["state"] == "cancel":
            raise StepInterrupted("已取消定时任务")
        return result

    def _accepted(self, source: dict, key: str, action: str) -> None:
        expected = "submit" if self.phase == "result" else self.phase
        if (key == self.key and source["page"] == self.page and source["frame"] == self.page.main_frame
                and action == expected):
            self.accepted = action

    def _state(self) -> str:
        state = self._status()
        errors = {
            "login": "淘宝登录已失效，请重新登录",
            "empty": "购物车为空",
            "challenge": "淘宝要求验证或限制访问，请在官网自行处理",
            "stock": "商品已失效、库存不足或无法配送",
            "changed": "订单金额已变化",
            "cashier": "意外跳转至收银台，请到淘宝核对订单",
        }
        if state in errors:
            raise _Halt(errors[state])
        return state

    def _snapshot(self) -> dict:
        cart = self.adapter.is_cart(self.page.url)
        if not cart and _host(self.page.url) not in _ORDERS:
            raise _Halt("已离开淘宝购物车或订单确认页")
        if cart:
            data = self.page.evaluate(
                "args => window.secKillScheduled(args[0], null, null, args[1])",
                [self.key, self.phase == "cart"],
            )
        else:
            data = self.page.evaluate("key => window.secKillScheduled(key)", self.key)
        if not isinstance(data, dict) or data.get("error") or (cart and not data.get("items")) or (
            not cart and not data.get("quickSubmit")
        ):
            code = data.get("error") if isinstance(data, dict) else None
            if cart:
                message = _CART_ERRORS.get(code) if isinstance(code, str) else None
                if code == "item" and message:
                    message += _field_diagnostic(data.get("fields"))
                elif code in {"checkout-missing", "checkout-disabled", "checkout-ambiguous", "checkout"} and message:
                    diag = _checkout_diagnostic(data.get("checkout"))
                    if diag:
                        message += "。本机诊断：" + diag
                raise _CartReadError(message or "购物车页面发生变化，请等待页面加载完成",
                                     code if isinstance(code, str) else "")
            if code == "order-item":
                raise _Halt("订单商品 ID、SKU、规格或数量不明确" + _field_diagnostic(data.get("fields")))
            if isinstance(code, str) and code.startswith("submit-"):
                diag = _button_diagnostic(data.get("checkout"), label="提交按钮", include_context=True)
                msg = "提交按钮缺失、不可用或有歧义"
                if diag:
                    msg += "。本机诊断：" + diag
                raise _Halt(msg)
            raise _Halt(code or "页面状态异常")
        return data

    def _cart(self) -> tuple[dict, dict | None]:
        state = self._state()
        if self.adapter.is_cart(self.page.url) and state in {"loading", "unknown"}:
            raise _CartReadError("购物车尚未加载完整或页面结构已变化", "loading")
        if state != "cart" or not self.adapter.is_cart(self.page.url) or not self.adapter.is_logged_in(self.page):
            raise _Halt("无法确认购物车和登录状态")
        data = self._snapshot()
        checkout = data.get("checkout") if isinstance(data.get("checkout"), dict) else None
        return {"items": data["items"]}, checkout

    def _prepare(self) -> None:
        self._tick()
        self.page.goto(self.adapter.meta["home"], wait_until="commit", timeout=min(45, self.timeout) * 1000)
        while self.phase == "start":
            self._tick()
            self._follow_popup()
            try:
                state = self._status()
            except Error:
                if self.page.is_closed():
                    raise StepInterrupted("已关闭淘宝窗口")
                state = "loading"
            if state == "challenge":
                raise _Halt("淘宝要求安全验证，请本人处理后重新开始")
            if state == "cart":
                if self.adapter.is_logged_in(self.page):
                    self.phase = "cart"
                    break
                self._hint("无法确认登录状态，请本人登录淘宝后打开购物车")
            else:
                result = self._advance(state)
                if result:
                    raise _Halt(result.message)
            self._pause(0.5)

        self.panel = self.page.context.new_page()
        self.panel.set_content((_RESOURCES / "taobao_confirm.html").read_text(encoding="utf-8"))
        self.page.bring_to_front()
        self.bus.emit(EventKind.SESSION, "请取消预选，核对实际数量后逐行勾选，数量正确无需调整。切换到「SecKill 本机核对」标签页读取商品。")

    def _read_selection(self) -> tuple[dict, dict | None]:
        while True:
            self._tick()
            reading = self._decision()["state"] == "read"
            if self.page.is_closed():
                raise StepInterrupted("已关闭淘宝窗口")
            reason = None
            try:
                if reading:
                    return self._cart()
                self._state()
            except _CartReadError as exc:
                reason = str(exc)
            except Error:
                if self.page.is_closed() or not self.adapter.is_cart(self.page.url):
                    raise
                reason = "浏览器暂时无法读取购物车，请等待页面加载完成"
            if not self.adapter.is_cart(self.page.url):
                raise _Halt("已离开淘宝购物车")
            if reading and reason:
                self._tick()
                message = f"读取失败：{reason}。修正后请再次点击「读取所选商品」。"
                if self.panel.evaluate("retryRead", message):
                    # 核对页关闭后也能排查。这里只记录固定提示和白名单字段状态。
                    logger.warning("淘宝购物车读取失败：%s", reason)
                    self.bus.log(message, "warning")
            self._pause(0.5)

    def _authorize(self) -> tuple[dict, dict]:
        cart, checkout = self._read_selection()
        self._tick()
        mode = "定时自动提交一次" if self.auto else "定时演练"
        lines = [f"{mode} · 北京时间 {self.target:%Y-%m-%d %H:%M:%S}",
                 f"实付款上限（含运费）￥{self.limit // 100}.{self.limit % 100:02d}"]
        diag = _checkout_diagnostic(checkout)
        if isinstance(checkout, dict) and checkout.get("state") == "disabled":
            lines.append(f"结算按钮暂不可点（{diag}），到点仅在其唯一且变为可点击后才结算")
            logger.warning("淘宝购物车提前核对通过但结算按钮暂不可点：%s", diag)
        elif diag:
            lines.append(diag)
        for item in cart["items"]:
            lines.append(f"\n{item['title']}\n商品 {item['id']} · SKU {item['sku']}\n"
                         f"{item['variant']} × {item['quantity']}")
        self.panel.evaluate("review", {"summary": "\n".join(lines), "auto": self.auto})
        self._hint("请在本机核对页确认任务明细并选择是否授权（收货信息留空默认使用淘宝账号默认收货地址）。")
        while True:
            self._tick()
            self._state()
            decision = self._decision()
            if decision["state"] == "authorized":
                confirmed, _ = self._cart()
                if confirmed != cart:
                    raise _Halt("所选商品已变化")
                self._tick()
                return cart, decision
            self._pause(0.5)

    def _cart_error(self, data: Any) -> _CartReadError:
        code = data.get("error") if isinstance(data, dict) else None
        message = _CART_ERRORS.get(code) if isinstance(code, str) else None
        if code == "item" and message:
            message += _field_diagnostic(data.get("fields"))
        elif code in {"checkout-missing", "checkout-disabled", "checkout-ambiguous", "checkout"} and message:
            diag = _checkout_diagnostic(data.get("checkout"))
            if diag:
                message += "。本机诊断：" + diag
        return _CartReadError(message or "购物车页面发生变化，请等待页面加载完成",
                              code if isinstance(code, str) else "")

    def _await_ready_cart(self, cart: dict) -> tuple[dict | None, dict | None]:
        state_errors = {
            "login": "淘宝登录已失效，请重新登录",
            "empty": "购物车为空",
            "challenge": "淘宝要求验证或限制访问，请在官网自行处理",
            "stock": "商品已失效、库存不足或无法配送",
            "changed": "订单金额已变化",
            "cashier": "意外跳转至收银台，请到淘宝核对订单",
        }
        first_try = True
        while True:
            remaining = self._tick()
            if not first_try and self._decision()["state"] != "authorized":
                raise _Halt("授权已失效")
            first_try = False
            if not self.adapter.is_cart(self.page.url):
                raise _Halt("无法确认购物车和登录状态")
            if any(marker in self.page.url for marker in self.adapter.meta["block_markers"]):
                raise _Halt(state_errors["challenge"])
            interval = min(1.5, self.deadline - monotonic(), _LATE_SECONDS + remaining)
            ttl = int(interval * 1000)
            if ttl <= 0:
                raise _Halt("点击前已超时")
            try:
                data = self.page.evaluate(
                    "args => window.secKillCartReady?.(...args) || null",
                    [self.key, cart, ttl],
                )
            except Error:
                if self.page.is_closed():
                    raise
                data = None
            if not isinstance(data, dict):
                try:
                    current, checkout = self._cart()
                except _CartReadError as exc:
                    if exc.code == "checkout-disabled" and remaining > -_LATE_SECONDS:
                        wait = min(_PRESALE_POLL_INTERVAL, _LATE_SECONDS + remaining, self.deadline - monotonic())
                        if wait > 0:
                            self._pause(wait)
                            continue
                    raise _Halt(f"到点复核失败：{exc}") from None
                if current != cart:
                    raise _Halt("到点复核时商品、SKU 或数量已变化")
                diag = _checkout_diagnostic(checkout)
                logger.info("淘宝到点复核购物车通过%s", f"：{diag}" if diag else "")
                return checkout, None

            state = data.get("state")
            if state in state_errors:
                raise _Halt(state_errors[state])
            if state in {"loading", "unknown"}:
                raise _Halt("到点复核失败：购物车尚未加载完整或页面结构已变化")
            if state != "cart" or not data.get("loggedIn"):
                raise _Halt("无法确认购物车和登录状态")
            if data.get("error") or not data.get("items"):
                exc = self._cart_error(data)
                if exc.code == "checkout-disabled" and remaining > -_LATE_SECONDS:
                    wait = min(_PRESALE_POLL_INTERVAL, _LATE_SECONDS + remaining, self.deadline - monotonic())
                    if wait > 0:
                        self._pause(wait)
                        continue
                raise _Halt(f"到点复核失败：{exc}") from None
            current = {"items": data["items"]}
            if current != cart:
                raise _Halt("到点复核时商品、SKU 或数量已变化")
            checkout = data.get("checkout") if isinstance(data.get("checkout"), dict) else None
            point = data.get("point") if data.get("armed") and isinstance(data.get("point"), dict) else None
            diag = _checkout_diagnostic(checkout)
            logger.info("淘宝到点复核购物车通过%s", f"：{diag}" if diag else "")
            return checkout, point

    def _countdown(self) -> None:
        self.phase = "waiting"
        self.deadline = self.started + self.initial_remaining + self.timeout
        start_remaining = self.clock.seconds_until(self.target)
        logger.info("淘宝定时任务已授权，进入倒计时（mode=%s，剩余约 %d 秒）",
                    "auto" if self.auto else "dry-run", max(0, ceil(start_remaining)))
        self.set_phase(TaskStatus.WAITING, "已授权，等待自动结算。可在本机核对页取消。")
        presync_eligible = (
            start_remaining > _PRESYNC_MIN_COUNTDOWN
            and isinstance(self.clock, Clock)
        )
        presync_started = False
        presync_applied = False
        presync_done = threading.Event()
        presync_holder: list[Any] = []
        brought_front = False

        def _bg_presync() -> None:
            try:
                presync_holder.append(self.clock.probe_ntp())
            except Exception:  # noqa: BLE001 - 静默复校异常不影响倒计时
                pass
            finally:
                presync_done.set()

        while True:
            if presync_started and not presync_applied and presync_done.is_set():
                presync_applied = True
                if presync_holder:
                    res = presync_holder[0]
                    updated, delta = self.clock.apply_resync(res, prefer_better=True)
                    if updated:
                        # 平滑同步基准，避免把本程序主动校时误判为系统时钟跳变。
                        self.initial_remaining -= delta
                        self.deadline -= delta
                        logger.info(
                            "淘宝临开抢静默 NTP 复校已更新：%s 偏移 %+.1f ms（变化 %+.1f ms）往返 %.1f ms",
                            res.source, res.offset_ms, delta * 1000, res.rtt_ms,
                        )
                        self.bus.emit(EventKind.CLOCK, str(res), "success")
                    else:
                        logger.info(
                            "淘宝临开抢静默 NTP 复校未更新，沿用当前时钟（源 %s 往返 %.1f ms）",
                            res.source or "none", res.rtt_ms,
                        )

            remaining = self._tick()
            if (
                presync_eligible
                and not presync_started
                and _PRESYNC_WINDOW_MIN <= remaining <= _PRESYNC_WINDOW_MAX
            ):
                presync_started = True
                logger.info("距目标时间约 %d 秒，后台启动静默低延迟 NTP 复校", ceil(remaining))
                threading.Thread(target=_bg_presync, daemon=True, name="clock-presync").start()

            if self._decision(max(0, ceil(remaining)))["state"] != "authorized":
                raise _Halt("授权已失效")
            if remaining <= 0:
                self.bus.emit(EventKind.COUNTDOWN, seconds=0.0)
                break
            if not brought_front and remaining <= 2.0:
                brought_front = True
                with contextlib.suppress(Error):
                    self.page.bring_to_front()
            if remaining > 0.15 and self._state() != "cart":
                raise _Halt("倒计时期间购物车页面已变化")
            self.bus.emit(EventKind.COUNTDOWN, seconds=max(0, remaining))
            remaining = self._tick()
            if remaining > 0:
                self._pause(min(1, remaining))
        logger.info("淘宝定时任务已到点，开始复核购物车")
        self.set_phase(TaskStatus.FIRING, "正在复核购物车并结算")

    def _reserve(self) -> None:
        # 同一数据目录、同一目标秒只消费一次，崩溃、超时也保留空标记。
        try:
            folder = data_dir() / "taobao-once"
            folder.mkdir(exist_ok=True)
            marker = folder / str(int(self.target.timestamp()))
            marker.touch(exist_ok=False)
        except FileExistsError:
            raise _Halt("该时刻已执行过一次，请先查单，勿重复提交") from None
        except OSError:
            raise _Halt("无法记录本次任务，已停止以防重复提交") from None

    def _click(self, action: str, snapshot: dict, prearmed_point: dict | None = None) -> None:
        remaining = self._tick()
        if self.panel.is_closed() or self.panel.url != "about:blank":
            raise StepInterrupted("已关闭本机核对页")
        if prearmed_point is None and self._decision()["state"] != "authorized":
            raise _Halt("授权已失效")
        others = [p for p in self.page.context.pages if p != self.page and _host(p.url) in _ORDERS]
        if others:
            raise _Halt("存在其他淘宝订单页，无法确定本次结算页面")
        if remaining > 0:
            raise _Halt("系统时间回退，任务已停止")
        if isinstance(prearmed_point, dict) and "x" in prearmed_point and "y" in prearmed_point:
            self.phase = action
            self.page.mouse.click(prearmed_point["x"], prearmed_point["y"])
        else:
            self.page.bring_to_front()
            remaining = self._tick()
            if remaining > 0:
                raise _Halt("系统时间回退，任务已停止")
            interval = min(1.5, self.deadline - monotonic())
            if action == "checkout":
                interval = min(interval, _LATE_SECONDS + remaining)
            ttl = int(interval * 1000)
            if ttl <= 0:
                raise _Halt("点击前已超时")
            handle = self.page.evaluate_handle(
                "args => window.secKillScheduled(...args)", [self.key, snapshot, ttl]
            ).as_element()
            if not handle:
                raise _Halt("点击前页面或订单信息已变化")
            self._tick()
            self.phase = action
            in_subframe = handle.evaluate("el => el.ownerDocument !== document")
            if in_subframe:
                point = handle.evaluate("""el => {
                    const frame = el.ownerDocument?.defaultView?.frameElement;
                    if (!frame) return null;
                    frame.scrollIntoView({block: 'center', inline: 'center'});
                    el.scrollIntoView({block: 'center', inline: 'center'});
                    const fr = frame.getBoundingClientRect();
                    const er = el.getBoundingClientRect();
                    if (er.width <= 0 || er.height <= 0) return null;
                    return {x: fr.left + er.left + er.width / 2, y: fr.top + er.top + er.height / 2};
                }""")
                if not isinstance(point, dict):
                    raise _Halt("点击前子框架按钮位置无效")
                self.page.mouse.click(point["x"], point["y"])
            else:
                handle.click(timeout=ttl, no_wait_after=True)
        if action == "checkout":
            logger.info("淘宝已点击结算按钮（本地放行点击 accepted=%s），等待确认订单页", self.accepted or "pending")
            self.set_phase(TaskStatus.FIRING, "已点击结算，正在等待淘宝确认订单页")
        elif action == "submit":
            logger.info("淘宝已点击提交订单按钮（本地放行点击 accepted=%s，尚未确认订单）", self.accepted or "pending")
            self.set_phase(TaskStatus.FIRING, "已点击提交订单（仅本地放行点击，等待订单确认）")

    def _review_wait_diagnostic(self, state: str, reason: str = "") -> str:
        host = _host(self.page.url)
        host_label = _host_label(self.adapter, self.page.url)
        order_tabs = sum(1 for p in self.page.context.pages if _host(p.url) in _ORDERS)
        safe_state = state if state in {"cart", "loading", "unknown", "review", "busy", "product", "home"} else "other"
        parts = [
            f"页域 {host_label}",
            f"页面状态 {safe_state}",
            f"点击放行 {self.accepted or 'none'}",
            f"订单标签页 {order_tabs if order_tabs < 10 else '10+'}",
        ]
        if safe_state == "busy" and reason in _STATUS_REASON_LABELS:
            parts.append(f"原因 {_reason_label(reason)}")
        if host in _ORDERS and safe_state == "unknown":
            try:
                raw_diag = self.page.evaluate("() => window.secKillReviewDiagnostic?.() || null")
            except Error:
                raw_diag = None
            raw_missing = raw_diag.get("missing") if isinstance(raw_diag, dict) else raw_diag
            if isinstance(raw_missing, list):
                labels = [_REVIEW_MISSING_LABELS[k] for k in raw_missing if isinstance(k, str) and k in _REVIEW_MISSING_LABELS]
                if labels:
                    parts.append("缺失项 " + "、".join(labels))
            if isinstance(raw_diag, dict):
                submit_diag = _button_diagnostic(raw_diag.get("submit"), label="提交按钮", include_context=True)
                if submit_diag:
                    parts.append(submit_diag)
        return "本机诊断：" + "，".join(parts)

    def _review(self, cart: dict, decision: dict) -> tuple[dict, dict | None]:
        review_started = monotonic()
        review_deadline = min(self.deadline, review_started + min(_REVIEW_WAIT_MAX, self.timeout))
        entered_order = False
        decision_checked_on_order = False
        last_state = "loading"
        last_reason = "loading"
        last_busy_logged = ""
        fatal = {
            "login": "淘宝登录已失效，请重新登录",
            "empty": "购物车为空",
            "stock": "商品已失效、库存不足或无法配送",
            "changed": "订单金额已变化",
        }
        probe: dict | None = None
        while True:
            now = monotonic()
            if now >= review_deadline:
                diag = self._review_wait_diagnostic(last_state, last_reason)
                if self.adapter.is_cart(self.page.url):
                    raise _Halt(f"等待确认订单页超时，页面仍停留在购物车，定时任务已停止。{diag}")
                raise _Halt(f"等待确认订单页就绪超时或页面结构变化，定时任务已停止。{diag}")
            self._tick()
            if self._follow_popup():
                logger.info("淘宝结算后已切换到新打开的确认订单标签页")
                with contextlib.suppress(Error):
                    self.page.bring_to_front()
            on_order = _host(self.page.url) in _ORDERS
            if not on_order:
                order_pages = [p for p in self.page.context.pages if p != self.page and _host(p.url) in _ORDERS]
                if len(order_pages) > 1:
                    raise _Halt("存在多个淘宝订单页，无法确定本次结算页面")
            probe = None
            reason = "unknown"
            if on_order:
                if not entered_order:
                    entered_order = True
                    logger.info("淘宝已进入确认订单页，等待立即支付/立即结算/提交按钮就绪")
                    self.set_phase(TaskStatus.FIRING, "已进入确认订单页，正在定位立即支付/提交按钮")
                if not decision_checked_on_order:
                    decision_checked_on_order = True
                    if self._decision()["state"] != "authorized":
                        raise _Halt("授权已失效")
                if any(marker in self.page.url for marker in self.adapter.meta["block_markers"]):
                    state = "challenge"
                    reason = "url-marker"
                else:
                    has_other_order = any(
                        p != self.page and _host(p.url) in _ORDERS for p in self.page.context.pages
                    )
                    allow_arm = bool(self.auto and self.accepted == "checkout" and not has_other_order)
                    ttl = int(min(1.5, max(0.0, self.deadline - monotonic())) * 1000)
                    try:
                        raw_probe = self.page.evaluate(
                            "args => window.secKillReviewProbe?.(...args) || {state: 'loading', reason: 'loading'}",
                            [self.key, self.phase, allow_arm, ttl, self.limit],
                        )
                    except Error:
                        if self.page.is_closed():
                            raise
                        raw_probe = None
                    if isinstance(raw_probe, dict):
                        probe = raw_probe
                        state = raw_probe.get("state", "loading")
                        reason = raw_probe.get("reason", "unknown") if isinstance(raw_probe.get("reason"), str) else "unknown"
                    else:
                        state = "loading"
                        reason = "loading"
            else:
                try:
                    info = self._status_info()
                    state = info["state"]
                    reason = info["reason"]
                except Error:
                    if self.page.is_closed():
                        raise
                    state = "loading"
                    reason = "loading"
            host_label = _host_label(self.adapter, self.page.url)
            if state == "challenge":
                reason_text = _reason_label(reason)
                msg = (
                    f"结算后页面出现安全验证/弹窗（原因 {reason_text}，页域 {host_label}），"
                    "已停止自动操作并保留浏览器。请在浏览器中手动处理，完成后关闭浏览器或点击「停止」"
                )
                raise _ManualHandoff(
                    OrderResult(False, "dom", "结算后页面出现安全验证，已交由本人手动处理"),
                    "结算后出现验证/弹窗，已停止自动操作并保留浏览器",
                    msg,
                )
            if state == "cashier":
                reason_text = _reason_label(reason)
                msg = (
                    f"结算后页面已进入支付/收银台（原因 {reason_text}，页域 {host_label}），"
                    "已停止自动操作并保留浏览器。请在浏览器中手动核对，完成后关闭浏览器或点击「停止」"
                )
                raise _ManualHandoff(
                    OrderResult(False, "dom", "结算后意外进入收银台，已交由本人手动核对"),
                    "结算后进入支付/收银台，已停止自动操作并保留浏览器",
                    msg,
                )
            if state in fatal:
                raise _Halt(fatal[state])
            if state == "busy" and reason != last_busy_logged:
                last_busy_logged = reason
                logger.info(
                    "结算后等待确认订单页期间检测到短暂提示（原因 %s，页域 %s），继续在等待窗口内只读观察",
                    _reason_label(reason), host_label,
                )
            elif state != "busy" and last_busy_logged:
                logger.info(
                    "结算后短暂提示已消失（当前状态 %s，页域 %s）",
                    _safe_state_label(state), host_label,
                )
                last_busy_logged = ""
            last_state = state
            last_reason = reason
            if state == "review" and self.accepted == "checkout" and on_order:
                break
            wait = min(_review_poll_interval(monotonic() - review_started), max(0.0, review_deadline - monotonic()))
            if wait > 0:
                self._pause(wait)

        if isinstance(probe, dict) and (probe.get("quickSubmit") or probe.get("error")):
            code = probe.get("error")
            if isinstance(code, str) and code.startswith("submit-"):
                diag = _button_diagnostic(probe.get("checkout"), label="提交按钮", include_context=True)
                msg = "提交按钮缺失、不可用或有歧义"
                if diag:
                    msg += "。本机诊断：" + diag
                raise _Halt(msg)
            if code:
                raise _Halt(str(code))
            raw_order = probe
            prearmed_point = probe.get("point") if probe.get("armed") and isinstance(probe.get("point"), dict) else None
        else:
            raw_order = self._snapshot()
            prearmed_point = None
        submit_diag = _button_diagnostic(raw_order.get("checkout"), label="提交按钮", include_context=True)
        order = {"quickSubmit": True, "total": raw_order.get("total") or ""}
        if order["total"]:
            try:
                total = parse_limit(order["total"])
            except ValueError:
                logger.warning("淘宝确认订单页实付金额格式未识别，按用户设置跳过金额核对（%s）", submit_diag)
                order["total"] = ""
            else:
                if total > self.limit:
                    if prearmed_point is not None:
                        with contextlib.suppress(Error):
                            self.page.evaluate("key => window.secKillDisarm?.(key)", self.key)
                    raise _Halt("含运费实付款超过上限")
                logger.info("淘宝确认订单页已定位提交按钮并通过实付上限检查（%s）", submit_diag)
        else:
            logger.info("淘宝确认订单页已定位提交按钮；实付金额未读出，按用户设置跳过明细核对（%s）", submit_diag)
        return order, prearmed_point

    def _receipt(self) -> OrderResult:
        self.phase = "result"
        self._last_result_busy_reason = ""
        self._seen_result_busy_reasons = []
        self._result_busy_cleared = False
        self._hint("已尝试提交（仅本地放行点击一次，尚未确认订单），请勿重复操作，正在只读观察淘宝回执")
        last_observed: tuple[str, str, str] | None = None
        form_logged = False
        while True:
            self._tick()
            with contextlib.suppress(Error):
                for page in self.page.context.pages:
                    if not page.is_closed() and _host(page.url) in _CASHIER_HOSTS:
                        self.page = page
                        break
            try:
                info = self._status_info()
                state = info["state"]
                reason = info["reason"]
                form_submitted = bool(info.get("formSubmitted"))
            except Error:
                if self.page.is_closed():
                    raise
                state = "loading"
                reason = "loading"
                form_submitted = False
            host_label = _host_label(self.adapter, self.page.url)
            if form_submitted and not form_logged:
                form_logged = True
                logger.info("提交后观测到放行的表单提交事件（页域 %s）", host_label)
            observed = (state, reason, host_label)
            if observed != last_observed:
                prev_state = last_observed[0] if last_observed else ""
                logger.info(
                    "提交后页面状态变化：状态 %s，原因 %s，页域 %s",
                    _safe_state_label(state), _reason_label(reason), host_label,
                )
                if prev_state == "busy" and state != "busy":
                    self._result_busy_cleared = True
                    self._last_result_busy_reason = ""
                    logger.info(
                        "提交后短暂提示已消失，当前状态 %s（原因 %s，页域 %s）",
                        _safe_state_label(state), _reason_label(reason), host_label,
                    )
                last_observed = observed

            if state == "busy" and self.accepted == "submit":
                if reason not in self._seen_result_busy_reasons:
                    self._seen_result_busy_reasons.append(reason)
                if self._last_result_busy_reason != reason:
                    self._last_result_busy_reason = reason
                    self._result_busy_cleared = False
                    reason_text = _reason_label(reason)
                    self.set_phase(
                        TaskStatus.FIRING,
                        f"已本地放行提交点击（尚未确认订单），检测到{reason_text}，继续只读观察",
                    )
                    self._hint(
                        f"已本地放行提交点击（尚未确认订单），页面出现{reason_text}（页域 {host_label}），"
                        "保持窗口并在等待时限内继续只读观察，不自动重试提交"
                    )
                wait = min(_RECEIPT_POLL_INTERVAL, max(0.0, self.deadline - monotonic()))
                if wait > 0:
                    self._pause(wait)
                continue

            if state == "receipt" and self.accepted == "submit":
                result = self._advance(state)
                suffix = "（此前短暂提示已消失）" if self._seen_result_busy_reasons else ""
                self._hold_browser_for_user(
                    "淘宝已确认下单，已停止自动操作并保留浏览器，请自行核对并付款",
                    f"淘宝已显示下单成功和订单号{suffix}（原因 {_reason_label(reason)}，页域 {host_label}），"
                    "已停止自动操作并保留浏览器。请在浏览器中自行核对并付款，完成后关闭浏览器或点击「停止」",
                )
                return result
            if state == "challenge" and self.accepted == "submit":
                reason_text = _reason_label(reason)
                msg = (
                    f"已本地放行提交点击（尚未确认订单），页面出现安全验证/弹窗（原因 {reason_text}，页域 {host_label}），"
                    "已停止自动操作并保留浏览器。请在浏览器中手动处理验证并核对订单（勿重复提交），完成后关闭浏览器或点击「停止」"
                )
                raise _ManualHandoff(
                    OrderResult(False, "dom", _UNCERTAIN),
                    "已放行提交点击，页面出现验证/弹窗（未确认订单），已停止自动操作并保留浏览器",
                    msg,
                )
            if state == "cashier" and self.accepted == "submit":
                reason_text = _reason_label(reason)
                msg = (
                    f"已本地放行提交点击（尚未确认订单），页面进入支付/收银台（原因 {reason_text}，页域 {host_label}），"
                    "已停止自动操作并保留浏览器。请在浏览器中手动核对并付款，完成后关闭浏览器或点击「停止」"
                )
                raise _ManualHandoff(
                    OrderResult(False, "dom", _UNCERTAIN),
                    "已放行提交点击，页面进入支付/收银台（未确认订单），已停止自动操作并保留浏览器",
                    msg,
                )
            if state in {"login", "stock", "failed"} and self.accepted == "submit":
                reason_text = _reason_label(reason)
                state_text = _safe_state_label(state)
                msg = (
                    f"已本地放行提交点击（尚未确认订单），页面进入 {state_text} 状态（原因 {reason_text}，页域 {host_label}），"
                    "已停止自动操作并保留浏览器。请在浏览器中核对订单（勿重复提交），完成后关闭浏览器或点击「停止」"
                )
                raise _ManualHandoff(
                    OrderResult(False, "dom", _UNCERTAIN),
                    f"已放行提交点击，检测到{state_text}（未确认订单），已停止自动操作并保留浏览器",
                    msg,
                )
            if state in {"cashier", "challenge", "login", "stock", "failed"}:
                raise _Halt(_UNCERTAIN)
            wait = min(_RECEIPT_POLL_INTERVAL, max(0.0, self.deadline - monotonic()))
            if wait > 0:
                self._pause(wait)

    def _timeout_handoff_messages(self) -> tuple[str, str]:
        host_label = "其他页"
        with contextlib.suppress(Error):
            if not self.page.is_closed():
                host_label = _host_label(self.adapter, self.page.url)
        if self._last_result_busy_reason:
            label = _reason_label(self._last_result_busy_reason)
            return (
                f"已尝试提交，页面持续出现{label}，结果待确认，已停止自动操作并保留浏览器",
                f"已本地放行提交点击一次（尚未确认订单），等待回执超时且页面持续出现{label}（页域 {host_label}），"
                "已停止自动操作并保留浏览器。请在「我的淘宝」核对订单（勿重复提交），完成后关闭浏览器或点击「停止」",
            )
        if self._seen_result_busy_reasons:
            labels = "、".join(_reason_label(r) for r in self._seen_result_busy_reasons)
            return (
                f"已尝试提交，期间曾出现短暂{labels}，结果待确认，已停止自动操作并保留浏览器",
                f"已本地放行提交点击一次（尚未确认订单），期间曾出现短暂{labels}随后消失，等待回执结束仍未确认订单"
                f"（页域 {host_label}），已停止自动操作并保留浏览器。请在「我的淘宝」核对订单（勿重复提交），完成后关闭浏览器或点击「停止」",
            )
        return (
            "已尝试提交，结果待确认，已停止自动操作并保留浏览器",
            f"已本地放行提交点击一次（尚未确认订单），等待回执结束仍未确认订单（页域 {host_label}），"
            "已停止自动操作并保留浏览器。请在「我的淘宝」核对订单（勿重复提交），完成后关闭浏览器或点击「停止」",
        )

    def run(self) -> OrderResult:
        context = self.page.context
        context.expose_binding("secKillAccepted", self._accepted)
        script = (_RESOURCES / "taobao_scheduled.js").read_text(encoding="utf-8")
        _install_script(context, f"shared => {script}(shared, '{self.key}')")
        try:
            self._prepare()
            cart, decision = self._authorize()
            self._countdown()
            _, checkout_point = self._await_ready_cart(cart)
            if self.auto:
                try:
                    self._reserve()
                except Exception:
                    with contextlib.suppress(Error):
                        self.page.evaluate("key => window.secKillDisarm?.(key)", self.key)
                    raise
            self._click("checkout", cart, prearmed_point=checkout_point)
            order, submit_point = self._review(cart, decision)
            if not self.auto:
                return OrderResult(False, "dom", "演练通过：已进入确认订单页并定位到提交按钮，未提交", {"rehearsed": True})
            self._click("submit", order, prearmed_point=submit_point)
            return self._receipt()
        except _ManualHandoff as handoff:
            self._hold_browser_for_user(handoff.phase_message, handoff.log_message)
            return handoff.result
        except (StepInterrupted, _Halt, Error) as exc:
            if self.phase in {"submit", "result"}:
                if self.accepted == "submit" and not isinstance(exc, StepInterrupted) and not self._is_stopped():
                    phase_msg, log_msg = self._timeout_handoff_messages()
                    self._hold_browser_for_user(phase_msg, log_msg)
                return OrderResult(False, "dom", _UNCERTAIN)
            if isinstance(exc, StepInterrupted):
                logger.info("淘宝定时任务已中止（phase=%s）", self.phase)
                raise
            if isinstance(exc, _Halt):
                logger.warning("淘宝定时任务停止（phase=%s）：%s", self.phase, exc)
                return OrderResult(False, "dom", str(exc))
            message = "淘宝页面或按钮操作超时" if isinstance(exc, TimeoutError) else "窗口关闭或页面发生变化"
            logger.warning("淘宝定时任务异常停止（phase=%s，%s）：%s", self.phase, type(exc).__name__, message)
            return OrderResult(False, "dom", message + "，定时任务已停止")
