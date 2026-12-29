"""无界面模式。

适合放在服务器或常开的机器上跑：登录一次，之后定时抢。
Ctrl+C 可以随时中止。
"""
from __future__ import annotations

import argparse
import signal
import sys
import time
from datetime import datetime

from .core.clock import Clock
from .core.events import Event, EventBus, EventKind
from .core.models import BEIJING, SeckillTask, TaskStatus, parse_limit
from .core.scheduler import SeckillScheduler
from .core.session import SessionManager

_QUIET = {EventKind.COUNTDOWN}


def _printer(bus: EventBus, countdown: bool = False) -> None:
    def handle(event: Event) -> None:
        if event.kind in _QUIET:
            if countdown:
                print(f"\r剩余 {event.data['seconds']:.1f} 秒，Ctrl+C 取消    ", end="", flush=True)
                if event.data["seconds"] <= 0:
                    print()
            return
        prefix = {
            "debug": "  ",
            "info": "  ",
            "warning": "! ",
            "error": "x ",
            "success": "* ",
        }.get(event.level, "  ")
        if event.message:
            print(f"{prefix}{event.message}", flush=True)

    bus.subscribe(handle)


def run_cli(args: argparse.Namespace, adapters, bus: EventBus, clock: Clock) -> int:
    scheduled_cart = args.taobao_mode != "manual"
    _printer(bus, scheduled_cart)

    if args.platform == "taobao" and "taobao" in adapters and not args.url:
        args.url = adapters["taobao"].meta["home"]
    if not args.url:
        print("错误：--cli 模式需要 --url")
        return 2

    from .adapters.registry import detect

    detected = detect(adapters, args.url)
    platform = args.platform or detected
    if platform not in adapters:
        print(f"错误：无法识别平台，可用平台：{', '.join(adapters)}")
        return 2
    if "taobao" in (detected, platform) and detected != platform:
        print("错误：请使用与平台匹配的淘宝 HTTPS 商品或购物车链接")
        return 2
    if platform == "taobao" and (args.headless or args.qty != 1 or args.timeout <= 0):
        print("错误：淘宝需要可见浏览器和正数时限，请在官方购物车内设置数量")
        return 2

    target: datetime | None = None
    if args.time:
        try:
            naive = datetime.strptime(args.time, "%Y-%m-%d %H:%M:%S")
            target = naive.replace(tzinfo=BEIJING) if scheduled_cart else naive.astimezone()
        except ValueError:
            print("错误：--time 格式应为 YYYY-MM-DD HH:MM:SS")
            return 2

    try:
        limit = parse_limit(args.max_total) if args.max_total is not None else None
    except ValueError as exc:
        print(f"参数有误：{exc}")
        return 2

    task = SeckillTask(
        platform=platform,
        url=args.url,
        target_time=target,
        quantity=args.qty,
        max_attempts=1 if scheduled_cart else args.attempts,
        timeout_seconds=args.timeout,
        prefer_api=not scheduled_cart and not args.no_api,
        headless=args.headless,
        taobao_mode=args.taobao_mode,
        limit_cents=limit,
    )
    errors = task.validate()
    if errors:
        print("参数有误：" + "；".join(errors))
        return 2

    if scheduled_cart and not adapters[platform].is_cart(args.url):
        print("错误：定时任务请使用淘宝购物车链接或留空")
        return 2
    if scheduled_cart and clock.seconds_until(target) <= 0:
        print("错误：北京时间已过，请重新设置")
        return 2
    if platform != "taobao" or (target and not scheduled_cart):
        print("正在与时间服务器校时…")
        result = clock.sync()
        print(f"  {result}")

    scheduler = SeckillScheduler(
        task=task,
        adapter=adapters[platform],
        session=SessionManager(platform),
        bus=bus,
        clock=clock,
    )

    def on_sigint(_sig: int, _frame: object) -> None:
        print("\n收到中断信号，正在停止…")
        scheduler.stop("sigint")

    signal.signal(signal.SIGINT, on_sigint)
    scheduler.start()

    try:
        while scheduler.is_alive():
            time.sleep(0.2)
    except KeyboardInterrupt:
        scheduler.stop("sigint")
        scheduler.join(timeout=10)

    if platform == "taobao":
        if scheduler.status == TaskStatus.CANCELLED:
            return 130
        return 0 if scheduler.status in (TaskStatus.SUCCEEDED, TaskStatus.REHEARSED) else 1
    return 0
