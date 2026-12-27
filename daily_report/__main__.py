"""CLI entry point: ``python -m daily_report``.

Default is offline-safe local preview (no SMTP).  Real sending requires
``--mode deliver --send`` AND ``DAILY_REPORT_ENABLE_SEND=1`` (plus the other
guards in config.send_guard).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

from daily_report.calendar import beijing_date, parse_now, schedule_times_utc
from daily_report.cloud_state import build_cloud_state_store
from daily_report.config import Settings, load_settings, send_guard, setup_logging
from daily_report.storage import Storage
from daily_report.workflow import (
    Outcome,
    collect_snapshot,
    deliver_report,
    preview_report,
    run_auto,
    run_morning,
)

logger = logging.getLogger("daily_report")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m daily_report",
        description="每日全球市场风险速览（默认预览不发信）",
    )
    p.add_argument(
        "--mode",
        choices=("preview", "collect", "deliver", "auto", "morning"),
        default="preview",
        help="preview=本地预览(默认); collect=07:30快照; deliver=冻结快照交付; auto=单阶段自动; morning=同runner完成07:30/07:40/08:00",
    )
    p.add_argument("--send", action="store_true", help="显式请求真实发送(还需 DAILY_REPORT_ENABLE_SEND=1)")
    p.add_argument("--report-date", help="报告日(北京时间业务日) YYYY-MM-DD，默认按 --now 的北京日期")
    p.add_argument("--now", help="模拟当前时间 ISO8601(无时区按北京时间)，用于复现/测试")
    p.add_argument("--data-dir", help="数据/归档目录，默认 ~/DailyReport")
    p.add_argument("--fixture-dir", help="离线夹具目录(仅测试/演示，正式流程不使用)")
    p.add_argument("--backfill", action="store_true", help="回补：创建新版本，不修改原版文件")
    p.add_argument("--wait", action="store_true", help="提前触发时等待至07:30窗口(受最大等待秒数限制)")
    p.add_argument("--json", action="store_true", help="输出非敏感结果摘要 JSON")
    return p


def _wait_until(target: datetime, max_seconds: float, sleep=time.sleep) -> bool:
    now = datetime.now(UTC)
    delta = (target - now).total_seconds()
    if delta <= 0:
        return True
    if delta > max_seconds:
        return False
    sleep(delta)
    return True


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Backfill is only supported as an explicit local deliver operation; it
    # never sends email.  Reject unsupported modes (e.g. morning --backfill
    # --send) at the entry before loading config/network/SMTP.
    if args.backfill and args.mode != "deliver":
        msg = "回补(backfill)仅支持 --mode deliver，已拒绝该模式（不发信/不告警）"
        print(msg, file=sys.stderr)
        return 2
    settings = load_settings(
        data_dir=args.data_dir,
        fixture_dir=args.fixture_dir,
        simulated_time=bool(args.now),
    )
    offline_mode = bool(settings.fixture_dir or settings.simulated_time)
    settings, isolation_notice = _isolate_offline_settings(settings, args.data_dir)
    if isolation_notice:
        print(isolation_notice, file=sys.stderr)
    elif offline_mode:
        print(
            "模拟/夹具模式：保留显式 --data-dir 路径；已禁用云端状态与真实投递",
            file=sys.stderr,
        )
    setup_logging(settings)
    if isolation_notice:
        logger.warning("%s", isolation_notice)
    elif offline_mode:
        logger.info("模拟/夹具模式：保留显式 --data-dir 路径；已禁用云端状态与真实投递")
    now = parse_now(args.now)
    report_date = (
        date.fromisoformat(args.report_date) if args.report_date else beijing_date(now)
    )
    storage = Storage(settings.db_path)
    state_store = None if offline_mode else build_cloud_state_store(settings)
    send_requested = bool(args.send) and not offline_mode
    started = datetime.now(UTC)

    if offline_mode and args.send:
        logger.warning("模拟/夹具模式已禁用真实投递，--send 被忽略")
    if args.mode == "preview" and args.send:
        logger.warning("preview 模式不支持真实发送(--send 仅在 deliver/auto 生效)，继续预览")
    if args.backfill and args.send:
        logger.warning("回补(backfill)不发送邮件，--send 被忽略")

    try:
        if args.mode == "preview":
            outcome = preview_report(
                settings,
                storage,
                report_date,
                now,
                fixture_dir=args.fixture_dir,
            )
        elif args.mode == "collect":
            times = schedule_times_utc(report_date)
            if now < times["snapshot"]:
                if args.wait and (times["snapshot"] - now).total_seconds() <= settings.wait_max_seconds:
                    time.sleep((times["snapshot"] - now).total_seconds())
                    now = times["snapshot"]
                else:
                    outcome = Outcome(
                        mode="collect",
                        report_date=report_date.isoformat(),
                        status="waiting",
                        waiting=True,
                        message="未到07:30快照窗口，未采集",
                    )
                    _emit(outcome, args.json)
                    return 0
            snap = collect_snapshot(
                settings,
                storage,
                report_date,
                now,
                fixture_dir=args.fixture_dir,
            )
            outcome = Outcome(
                mode="collect",
                report_date=report_date.isoformat(),
                status=snap.get("status", "collected"),
                message=f"快照状态={snap.get('status')} 采集时间={snap.get('actual_collection_time_utc')}",
            )
        elif args.mode == "deliver":
            outcome = deliver_report(
                settings,
                storage,
                report_date,
                now,
                send_requested=send_requested,
                fixture_dir=args.fixture_dir,
                backfill=args.backfill,
                state_store=state_store,
            )
        elif args.mode == "morning":
            outcome = run_morning(
                settings,
                storage,
                report_date,
                now,
                send_requested=send_requested,
                fixture_dir=args.fixture_dir,
                wait=args.wait if args.wait else True,
                state_store=state_store,
            )
        else:
            outcome = run_auto(
                settings,
                storage,
                report_date,
                now,
                send_requested=send_requested,
                fixture_dir=args.fixture_dir,
                backfill=args.backfill,
                wait=args.wait,
                state_store=state_store,
            )
        if args.mode != "preview":
            storage.record_run(report_date, args.mode, started, datetime.now(UTC), outcome.status, outcome.message)
        _emit(outcome, args.json)
        if outcome.send_denied:
            return 2
        if outcome.status in (
            "send_failed", "delivery_unknown", "state_sync_failed", "alert_failed",
        ):
            return 1
        return 0
    except Exception as exc:  # noqa: BLE001
        # Never log exception messages/tracebacks that may include SMTP
        # recipients or secrets; only the exception class name.
        logger.error("运行失败: %s", type(exc).__name__)
        try:
            storage.record_run(report_date, args.mode, started, datetime.now(UTC), "failed", type(exc).__name__)
        except Exception:  # noqa: BLE001
            pass
        # Use the actual exception time (not the earlier entry time) for the
        # 08:00 gate; early exceptions must not send alerts.
        exc_now = datetime.now(UTC)
        # Attempt deduped alert only for a real scheduled/delivery send path,
        # never in preview/fixture/simulated-time/backfill mode.
        if (
            send_requested
            and args.mode in ("deliver", "auto", "morning")
            and not args.backfill
            and not args.fixture_dir
            and not args.now
            and not settings.simulated_time
        ):
            allowed, _ = send_guard(
                settings,
                send_requested=True,
                fixture_dir=args.fixture_dir,
                now_utc=exc_now,
                report_date=report_date,
            )
            if allowed:
                from daily_report.workflow import _send_alert_deduped

                _send_alert_deduped(
                    settings, storage, report_date, f"运行异常: {type(exc).__name__}", exc_now, None,
                    state_store=state_store,
                )
        return 1


def _formal_data_roots() -> set[Path]:
    roots = {(Path("~") / "DailyReport").expanduser().resolve()}
    env_raw = os.environ.get("DAILY_REPORT_DATA_DIR")
    if env_raw:
        roots.add(Path(env_raw).expanduser().resolve())
    return roots


def _isolate_offline_settings(
    settings: Settings, explicit_data_dir: str | None
) -> tuple[Settings, str | None]:
    """Isolate fixture/simulated CLI data away from formal default SQLite.

    Explicit different --data-dir keeps original path behavior.  Missing
    --data-dir or resolving to the formal default/env directory switches to
    <formal_root>/simulation and disables cloud state and real delivery.
    Returns (settings, isolation_notice_or_None).
    """
    offline = bool(settings.fixture_dir or settings.simulated_time)
    if not offline:
        return settings, None
    formal_roots = _formal_data_roots()
    if explicit_data_dir is None:
        target_root = settings.data_dir.resolve()
        should_isolate = True
    else:
        target_root = Path(explicit_data_dir).expanduser().resolve()
        should_isolate = target_root in formal_roots
    if should_isolate:
        isolated = target_root / "simulation"
        notice = (
            f"模拟/夹具模式：数据目录已隔离 {target_root} -> {isolated}；"
            "已禁用云端状态与真实投递"
        )
        new_settings = replace(
            settings,
            data_dir=isolated,
            persistence="local",
            enable_send=False,
            disable_send=True,
        )
        return new_settings, notice
    # Explicit isolated temporary --data-dir: keep path compatibility, but
    # still disable cloud state and real delivery for fixture/simulated runs.
    return (
        replace(settings, persistence="local", enable_send=False, disable_send=True),
        None,
    )


def _emit(outcome: Outcome, as_json: bool) -> None:
    if as_json:
        print(json.dumps(outcome.to_dict(), ensure_ascii=False))
    else:
        logger.info("结果: %s", json.dumps(outcome.to_dict(), ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
