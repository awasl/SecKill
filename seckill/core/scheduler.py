"""任务调度器。

阶段顺序：登录 → 选规格 → 等待开抢时刻 → 开抢。
登录与准备都在等待之前完成，到点后直接进入抢购。
"""
from __future__ import annotations

import threading
import time

from ..adapters.base import BaseAdapter, StepInterrupted
from ..adapters.taobao import TaobaoAdapter
from ..drivers.browser import BrowserSession
from ..utils.logger import get_logger
from .clock import Clock
from .events import EventBus, EventKind
from .executor import SeckillExecutor
from .models import SeckillTask, TaskStatus
from .session import SessionManager

logger = get_logger(__name__)

#: 提前多少秒进入「临战」状态（此时开始高频倒计时）
FINAL_STRETCH = 5.0
#: 倒计时超过该时长时，临开抢前自动执行一次静默低延迟 NTP 复校
_PRESYNC_MIN_COUNTDOWN = 180.0
#: 静默复校触发窗口（距目标时间 60–105 秒）
_PRESYNC_WINDOW_MIN = 60.0
_PRESYNC_WINDOW_MAX = 105.0


class SeckillScheduler(threading.Thread):
    """一个任务一个线程。``stop()`` 之后各阶段都会尽快退出。"""

    def __init__(
        self,
        task: SeckillTask,
        adapter: BaseAdapter,
        session: SessionManager,
        bus: EventBus,
        clock: Clock,
    ) -> None:
        super().__init__(daemon=True, name=f"seckill-{task.platform}")
        self.task = task
        self.adapter = adapter
        self.session_mgr = session
        self.bus = bus
        self.clock = clock
        self.stop_event = threading.Event()
        self._stop_reason = ""
        self._browser: BrowserSession | None = None
        self.status = TaskStatus.IDLE

    # ------------------------------------------------------------------ 控制

    def stop(self, reason: str = "manual") -> None:
        allowed = {"ui-stop", "ui-close", "sigint", "manual"}
        safe_reason = reason if reason in allowed else "manual"
        labels = {
            "ui-stop": "界面停止按钮",
            "ui-close": "关闭主窗口",
            "sigint": "终端中断信号",
            "manual": "外部停止调用",
        }
        if not self.stop_event.is_set():
            self._stop_reason = safe_reason
            self.bus.log(f"收到停止指令（来源 {labels[safe_reason]}），正在收尾…", "warning")
        self.stop_event.set()

    def _stopped(self) -> bool:
        return self.stop_event.is_set()

    def _phase(self, status: TaskStatus, message: str) -> None:
        self.status = status
        self.bus.emit(EventKind.PHASE, message, "info", status=status.value)

    # ------------------------------------------------------------------ 主流程

    def run(self) -> None:
        try:
            self._run()
        except StepInterrupted:
            logger.info("抢单任务已中止（platform=%s）", self.task.platform)
            self._phase(TaskStatus.CANCELLED, "已中止")
            self.bus.emit(EventKind.CANCELLED, "抢单已中止", "warning")
        except Exception as exc:  # noqa: BLE001 - 兜底，保证浏览器一定被关掉
            if isinstance(self.adapter, TaobaoAdapter):
                logger.warning("淘宝流程异常终止（%s）", type(exc).__name__)
                self._phase(TaskStatus.FAILED, "淘宝流程异常")
                self.bus.emit(EventKind.ERROR, "请检查浏览器是否可用，若已提交请先在淘宝核对订单", "error")
                return
            logger.exception("抢单线程异常")
            self._phase(TaskStatus.FAILED, "异常终止")
            self.bus.emit(EventKind.ERROR, f"{type(exc).__name__}: {exc}", "error")
        finally:
            if self._browser:
                self._browser.close()
                self._browser = None

    def _run(self) -> None:
        self.adapter.bind_stop(self._stopped, lambda: self._stop_reason)
        if isinstance(self.adapter, TaobaoAdapter):
            self._run_taobao(self.adapter)
            return

        # ---------- 1. 准备：启动浏览器 + 登录 + 打开商品页 ----------
        self._phase(TaskStatus.PREPARING, "正在启动浏览器")
        browser = BrowserSession(
            profile_dir=self.session_mgr.dir,
            headless=self.task.headless,
        )
        self._browser = browser
        browser.start()

        self._ensure_login(browser)

        # _ensure_login 已打开商品页，这里只做规格选择等后续准备
        prep_steps = (self.adapter.dom_cfg.get("specs") or [])
        if prep_steps:
            self.bus.log("选择规格…")
            prep = self.adapter.run_steps(browser.page, prep_steps, self.task)
            if not prep.ok:
                self.bus.log(f"选规格未完全成功：{prep.message}（继续尝试）", "warning")
        else:
            self.bus.log("商品页已就绪")

        blocked = self.adapter.check_blocked(browser.page)
        if blocked:
            raise RuntimeError(
                f"页面被平台风控拦截（命中特征：{blocked}）。"
                "建议先点「重新扫码登录」建立登录态再试，或过一会儿再抢。"
            )

        # ---------- 2. 等待：到点前保持就绪 ----------
        if self.task.target_time:
            self._phase(TaskStatus.WAITING, "已就绪，等待开抢")
            if not self._wait_until(self.task.target_time):
                raise StepInterrupted("用户中止")
        if self._stopped():
            raise StepInterrupted("用户中止")

        # ---------- 3. 开抢 ----------
        self._phase(TaskStatus.FIRING, "开始抢购")
        self.bus.emit(EventKind.STATUS, "抢购中…", "warning")
        executor = SeckillExecutor(
            adapter=self.adapter,
            session=browser,
            task=self.task,
            bus=self.bus,
            clock=self.clock,
            stop_event=self.stop_event,
        )
        result = executor.run()

        if result.ok:
            browser.screenshot("success")
            self._phase(TaskStatus.SUCCEEDED, "抢购成功")
            self.bus.emit(EventKind.SUCCESS, "抢购成功，请尽快完成付款！", "success")
        elif result.detail.get("reason") == "user":
            self._phase(TaskStatus.CANCELLED, "已中止")
            self.bus.emit(EventKind.CANCELLED, "抢单已中止", "warning")
        else:
            browser.screenshot("failure")
            self._phase(TaskStatus.FAILED, "抢购失败")
            self.bus.emit(EventKind.FAILURE, result.message or "抢购失败", "error")

    # ------------------------------------------------------------------ 细节

    def _run_taobao(self, adapter: TaobaoAdapter) -> None:
        # 淘宝任务只走可见浏览器，不进入通用重试、截图和接口通道。
        if self.task.headless or not adapter.match(self.task.url) or self.task.timeout_seconds <= 0:
            raise ValueError("淘宝任务参数无效")
        scheduled = self.task.taobao_mode != "manual"
        if scheduled:
            errors = self.task.validate()
            if not errors and self.clock.seconds_until(self.task.target_time) <= 0:
                errors.append("北京时间已过，请重新设置")
            if not errors and not adapter.is_cart(self.task.url):
                errors.append("定时任务请直接使用淘宝购物车链接或留空")
            if errors:
                self._phase(TaskStatus.FAILED, "定时任务参数有误")
                self.bus.emit(EventKind.FAILURE, "；".join(errors), "error")
                return
        elif self.task.target_time:
            self._phase(TaskStatus.WAITING, "等待打开淘宝")
            if not self._wait_until(self.task.target_time):
                raise StepInterrupted("用户中止")
        logger.info("淘宝任务启动（mode=%s，timeout=%ss）", self.task.taobao_mode, self.task.timeout_seconds)
        self._phase(TaskStatus.PREPARING, "请在浏览器中完成淘宝购物车操作")
        self._browser = BrowserSession(profile_dir=self.session_mgr.dir, standard=True)
        self._browser.start()
        if scheduled:
            from ..adapters.taobao_scheduled import ScheduledCheckout

            result = ScheduledCheckout(adapter, self._browser.page, self.task, self.clock, self._phase).run()
        else:
            result = adapter.checkout(self._browser, self.task)
        if result.detail.get("rehearsed"):
            logger.info("淘宝定时演练通过：%s", result.message)
            self._phase(TaskStatus.REHEARSED, result.message)
        elif result.ok:
            logger.info("淘宝任务成功：%s", result.message)
            self._phase(TaskStatus.SUCCEEDED, "淘宝已确认下单")
            self.bus.emit(EventKind.SUCCESS, result.message, "success")
        else:
            logger.warning("淘宝任务未确认：%s", result.message)
            self._phase(TaskStatus.FAILED, "淘宝下单未确认")
            self.bus.emit(EventKind.FAILURE, result.message, "error")

    def _ensure_login(self, browser: BrowserSession) -> None:
        """复用登录态；失效时才引导扫码。

        直接用商品页检验登录态：未登录会跳转到登录页。
        比先开首页再查 Cookie 更可靠（不同域名的 Cookie 可能看到的不一样）。
        """
        page = browser.page
        target = self.task.url or self.adapter.meta.get("home") or ""
        if not target:
            return
        try:
            page.goto(target, wait_until="domcontentloaded", timeout=45_000)
        except Exception as exc:  # noqa: BLE001
            self.bus.log(f"打开页面失败：{exc}", "warning")
            return

        import time as _t
        _t.sleep(3)

        # 判断是否真的在登录页：标题是"登录"或 URL 含 passport/login.jhtml，
        # 不能简单检查 URL 是否包含 "login"（天猫商品页 SSR 路径自带 login_j）
        url = page.url or ""
        title = ""
        try:
            title = page.title() or ""
        except Exception:  # noqa: BLE001
            pass
        is_login_page = (
            title.strip() == "登录"
            or "passport" in url
            or "login.jhtml" in url
            or "havanaone" in url
        )

        if is_login_page or self.adapter.check_blocked(page):
            self.bus.log("登录态失效或不存在，需要扫码登录", "warning")
            if not self.adapter.login(browser):
                raise RuntimeError("登录失败，无法继续抢单")
            self.session_mgr.mark_login("扫码登录")
            self.bus.emit(EventKind.SESSION, "登录成功", "success")
            # 登录后重新打开商品页
            try:
                page.goto(target, wait_until="domcontentloaded", timeout=45_000)
                _t.sleep(3)
            except Exception as exc:  # noqa: BLE001
                self.bus.log(f"登录后重新打开页面失败：{exc}", "warning")
        else:
            self.bus.emit(EventKind.SESSION, "已复用已有登录态", "success")
            self.bus.log("登录态有效，跳过扫码")

    def _wait_until(self, target) -> bool:
        """等到目标时刻。返回 False 表示被中止。"""
        last_emit = 0.0
        initial_remain = self.clock.seconds_until(target)
        presync_eligible = (
            initial_remain > _PRESYNC_MIN_COUNTDOWN
            and isinstance(self.clock, Clock)
        )
        presync_started = False
        presync_done = threading.Event()
        presync_holder: list[object] = []

        def _bg_presync() -> None:
            try:
                presync_holder.append(self.clock.probe_ntp())
            except Exception:  # noqa: BLE001 - 静默复校失败不影响倒计时
                pass
            finally:
                presync_done.set()

        presync_applied = False
        while not self._stopped():
            if presync_started and not presync_applied and presync_done.is_set():
                presync_applied = True
                if presync_holder:
                    res = presync_holder[0]
                    updated, delta = self.clock.apply_resync(res, prefer_better=True)
                    if updated:
                        logger.info(
                            "临开抢静默 NTP 复校已更新：%s 偏移 %+.1f ms（变化 %+.1f ms）往返 %.1f ms",
                            res.source, res.offset_ms, delta * 1000, res.rtt_ms,
                        )
                        self.bus.emit(EventKind.CLOCK, str(res), "success")
                    else:
                        logger.info(
                            "临开抢静默 NTP 复校未更新，沿用当前时钟（源 %s 往返 %.1f ms）",
                            res.source or "none", res.rtt_ms,
                        )

            remain = self.clock.seconds_until(target)
            if remain <= 0:
                self.bus.emit(EventKind.COUNTDOWN, "", "info", seconds=0.0)
                return True

            if (
                presync_eligible
                and not presync_started
                and _PRESYNC_WINDOW_MIN <= remain <= _PRESYNC_WINDOW_MAX
            ):
                presync_started = True
                threading.Thread(target=_bg_presync, daemon=True, name="clock-presync").start()

            now = time.monotonic()
            if now - last_emit >= 0.05:
                self.bus.emit(EventKind.COUNTDOWN, "", "info", seconds=remain)
                last_emit = now

            # 越接近开抢，轮询越密；但用 Event.wait 保证随时可被中止
            if remain > FINAL_STRETCH:
                self.stop_event.wait(0.5)
            elif remain > 1.0:
                self.stop_event.wait(0.05)
            else:
                self.stop_event.wait(0.005)
        return False
