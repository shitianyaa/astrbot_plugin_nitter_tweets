"""历史推送的单条重推、批量排队和分组执行。"""

from __future__ import annotations

import asyncio
import copy
import time

try:
    from ..ai import translation_task
    from ..shared import safe_block_log
    from ..shared.delivery_trace import delivery_reason
    from ..storage import PushHistoryRecord
    from .config import ScheduleGroup
    from .models import PendingTweetBatch
except ImportError:
    from ai import translation_task
    from scheduler.config import ScheduleGroup
    from scheduler.models import PendingTweetBatch
    from shared import safe_block_log
    from shared.delivery_trace import delivery_reason
    from storage import PushHistoryRecord


# One batched replay limited to one page of the history view (same cap as
# build_history's per-page limit).
REPLAY_BATCH_MAX_RECORDS = 50


class PushHistoryReplayer:
    """按调用绑定宿主，单条和批量重推共用调度器的在途记录与任务状态。"""

    def __init__(self, host):
        self._host = host

    async def replay_push_history(
        self,
        record_id: int,
        target_umos: list[str] | None = None,
    ) -> dict[str, object]:
        """Replay one stored delivery to current targets in its group."""
        host = self._host
        if record_id <= 0:
            return {"success": False, "error": "未找到推送记录"}
        # 检查与登记之间无挂起点：与批量重推共享在途集合，避免同一记录
        # 同时走单条与批量两条路径重复发送。
        if record_id in host._replay_inflight_ids:
            return {"success": False, "error": "该记录正在重推中，请稍后再试"}
        host._replay_inflight_ids.add(record_id)
        try:
            return await host._replay_push_history_once(record_id, target_umos)
        finally:
            host._replay_inflight_ids.discard(record_id)

    async def replay_push_history_once(
        self,
        record_id: int,
        target_umos: list[str] | None = None,
    ) -> dict[str, object]:
        host = self._host
        record = await host.storage.get_push_history_record(record_id)
        if record is None:
            return {"success": False, "error": "未找到推送记录"}

        group = host._schedule_group(record.group_id)
        if group is None:
            return {
                "success": False,
                "error": f"未找到分组：{record.group_id}",
            }
        if not group.enabled:
            return {
                "success": False,
                "error": f"分组已停用：{host._push_group_label(group)}",
            }
        if not group.targets:
            return {
                "success": False,
                "error": "当前分组没有有效推送目标，请先维护推送目标",
            }

        selected_targets = host._dedupe_targets(
            [str(target or "").strip() for target in (target_umos or [])]
        )
        if selected_targets:
            current_targets = set(group.targets)
            invalid_targets = [
                target for target in selected_targets if target not in current_targets
            ]
            if invalid_targets:
                return {
                    "success": False,
                    "error": "只能选择当前分组当前配置中的推送目标",
                    "invalid_targets": invalid_targets,
                }
            targets = selected_targets
        else:
            targets = list(group.targets)
        if not targets:
            return {
                "success": False,
                "error": "请选择要重新推送的推送目标",
            }

        replay_tweet = copy.deepcopy(record.tweet)
        batch = PendingTweetBatch(
            username=record.username,
            instance=record.instance,
            tweets=[replay_tweet],
            fetched_ids=[record.status_id] if record.status_id else [],
            seen_ids=[],
            account_index=1,
            account_total=1,
            tweet_index=1,
            tweet_total=1,
            # History replay is an explicit recovery action and always sends
            # the complete tweet, regardless of the current group mode.
            media_only=False,
            omit_status_url=bool(getattr(group, "omit_status_url", True)),
            hide_original_when_translated=bool(
                getattr(group, "hide_original_when_translated", False)
            ),
        )
        try:
            await host._translate_subscription(
                batch.tweets,
                targets[0] if targets else None,
                enabled=group.translate_enabled,
            )
            await host.media.attach_media(batch.tweets)
        except Exception as exc:
            safe_block_log(
                "warning",
                f"[NitterTweets] 重新推送媒体准备失败，继续发送文本: record={record_id}, error={type(exc).__name__}",
            )
        except BaseException:
            await host._cleanup_batch_media(batch)
            raise

        success_targets = 0
        failed_targets: dict[str, str] = {}
        group_label = host._push_group_label(group)
        try:
            for target_index, target in enumerate(targets):
                try:
                    outcome = await host.sender.send_to_umo_with_outcome(
                        host.context,
                        target,
                        record.username,
                        record.instance,
                        batch.tweets,
                        group_label=group_label,
                        batch_summary="",
                        tweet_start_index=1,
                        media_only=False,
                        omit_status_url=batch.omit_status_url,
                        hide_original_when_translated=(
                            batch.hide_original_when_translated
                        ),
                    )
                    delivery_complete = host._delivery_is_complete(outcome)
                    history_status_ids = host._delivery_history_status_ids(
                        outcome, batch.tweets
                    )
                    if history_status_ids:
                        await host._record_batch_push_history(
                            group.group_id,
                            batch,
                            target,
                            "replay",
                            delivery_status=host._delivery_history_status(outcome),
                            delivery_error=host._delivery_history_error(outcome),
                            status_ids=history_status_ids,
                        )
                    if delivery_complete:
                        success_targets += 1
                    else:
                        failed_targets[target] = (
                            getattr(outcome, "error", "")
                            or getattr(outcome, "delivery_error", "")
                            or "send failed"
                        )
                except Exception as exc:
                    failed_targets[target] = str(exc)
                    safe_block_log(
                        "warning",
                        "[NitterTweets] 重新推送失败: "
                        f"record={record_id}, error={delivery_reason(exc)}",
                    )
                if target_index < len(targets) - 1 and group.send_target_interval > 0:
                    await asyncio.sleep(group.send_target_interval)
        finally:
            await host._cleanup_batch_media(batch)

        return {
            "success": success_targets > 0,
            "error": "" if success_targets > 0 else "重新推送失败",
            "record_id": record_id,
            "target_count": len(targets),
            "success_targets": success_targets,
            "total_targets": len(targets),
            "failed_targets": failed_targets,
        }

    async def replay_push_history_batch(
        self,
        record_ids: list[int],
        targets_by_group: dict[str, list[str]] | None = None,
    ) -> dict[str, object]:
        """Queue a background batch replay of stored deliveries per group.

        Records are grouped by their original ``group_id``; each group is
        aggregated per subscription source and sent through
        ``send_merged_to_umo`` so QQ targets get merged forward whenever the
        configured ``merge_tweet_threshold`` is reached.
        """
        host = self._host
        ids: list[int] = []
        seen_ids: set[int] = set()
        for raw in record_ids or []:
            # 布尔与非整数浮点会被 int() 静默转义（True→1、12.7→12），
            # 会指向错误的记录，直接丢弃。
            if isinstance(raw, bool) or (
                isinstance(raw, float) and not raw.is_integer()
            ):
                continue
            try:
                record_id = int(raw)
            except (TypeError, ValueError):
                continue
            if record_id > 0 and record_id not in seen_ids:
                seen_ids.add(record_id)
                ids.append(record_id)
        if not ids:
            return {"success": False, "error": "请选择要重新推送的记录"}
        if len(ids) > REPLAY_BATCH_MAX_RECORDS:
            return {
                "success": False,
                "error": f"单次批量重推最多 {REPLAY_BATCH_MAX_RECORDS} 条记录",
            }
        # Fast pre-check only; the authoritative re-entry check runs right
        # before create_task with no await in between (see below).
        if host._replay_batch_task is not None and not host._replay_batch_task.done():
            return {"success": False, "error": "已有批量重推正在进行，请稍后再试"}

        records_by_group: dict[str, list[PushHistoryRecord]] = {}
        skipped: list[dict[str, str]] = []
        for record_id in ids:
            if record_id in host._replay_inflight_ids:
                skipped.append(
                    {"record_id": str(record_id), "reason": "记录正在重推中"}
                )
                continue
            record = await host.storage.get_push_history_record(record_id)
            if record is None:
                skipped.append(
                    {"record_id": str(record_id), "reason": "未找到推送记录"}
                )
                continue
            group_id = str(record.group_id or "").strip()
            if not group_id:
                skipped.append(
                    {"record_id": str(record_id), "reason": "未找到推送记录"}
                )
                continue
            if not str(record.username or "").strip():
                skipped.append(
                    {
                        "record_id": str(record_id),
                        "reason": "记录缺少订阅源用户名",
                    }
                )
                continue
            records_by_group.setdefault(group_id, []).append(record)

        group_plans: list[tuple[ScheduleGroup, list[PushHistoryRecord], list[str]]] = []
        for group_id, records in records_by_group.items():
            group = host._schedule_group(group_id, log_invalid_targets=False)
            if group is None:
                skipped.append({"group_id": group_id, "reason": "未找到分组"})
                continue
            if not group.enabled:
                skipped.append(
                    {
                        "group_id": group_id,
                        "reason": f"分组已停用：{host._push_group_label(group)}",
                    }
                )
                continue
            if not group.targets:
                skipped.append(
                    {"group_id": group_id, "reason": "当前分组没有有效推送目标"}
                )
                continue
            # 显式空选择（API 传 `{"g": []}`）与未传该组是两回事：
            # 前者按「未选择推送目标」跳过，后者才回退全部分组目标。
            requested_raw = (targets_by_group or {}).get(group_id)
            if requested_raw is None:
                targets = list(group.targets)
            else:
                requested = host._dedupe_targets(
                    [str(target or "").strip() for target in requested_raw]
                )
                if not requested:
                    skipped.append({"group_id": group_id, "reason": "未选择推送目标"})
                    continue
                current_targets = set(group.targets)
                valid_targets = [
                    target for target in requested if target in current_targets
                ]
                for target in requested:
                    if target not in current_targets:
                        skipped.append(
                            {
                                "group_id": group_id,
                                "target": target,
                                "reason": "推送目标已不在当前分组配置中",
                            }
                        )
                if not valid_targets:
                    continue
                targets = valid_targets
            group_plans.append((group, records, targets))

        if not group_plans:
            return {"success": False, "error": "没有可重推的记录", "skipped": skipped}

        # Authoritative re-entry check: from here to create_task there is no
        # await, so two concurrent triggers cannot both claim the slot and a
        # task handle can never be overwritten (which would orphan it beyond
        # stop()'s reach).
        if host._replay_batch_task is not None and not host._replay_batch_task.done():
            return {"success": False, "error": "已有批量重推正在进行，请稍后再试"}
        if host._replay_batch_stopping:
            return {"success": False, "error": "调度器正在停止，批量重推已取消"}

        # 在途冲突过滤同样无挂起点：规划期间被单条重推抢先登记的记录在此
        # 剔除，随后一次性登记本批记录，两条路径不会并发发送同一记录。
        if host._replay_inflight_ids:
            filtered_plans: list[
                tuple[ScheduleGroup, list[PushHistoryRecord], list[str]]
            ] = []
            for group, records, targets in group_plans:
                kept_records = []
                for record in records:
                    if record.id in host._replay_inflight_ids:
                        skipped.append(
                            {
                                "record_id": str(record.id),
                                "reason": "记录正在重推中",
                            }
                        )
                    else:
                        kept_records.append(record)
                if kept_records:
                    filtered_plans.append((group, kept_records, targets))
            group_plans = filtered_plans
        planned_ids = [
            record.id for _group, records, _targets in group_plans for record in records
        ]
        if not planned_ids:
            return {"success": False, "error": "没有可重推的记录", "skipped": skipped}
        host._replay_inflight_ids.update(planned_ids)

        triggered = sum(len(records) for _group, records, _targets in group_plans)
        host._replay_batch_task = asyncio.create_task(
            host._run_replay_push_history_batch(group_plans, planned_ids)
        )
        return {
            "success": True,
            "error": "",
            "triggered": triggered,
            "groups": [
                {
                    "group_id": group.group_id,
                    "record_count": len(records),
                    "target_count": len(targets),
                }
                for group, records, targets in group_plans
            ],
            "skipped": skipped,
        }

    async def run_replay_push_history_batch(
        self,
        group_plans: list[tuple[ScheduleGroup, list[PushHistoryRecord], list[str]]],
        inflight_ids: list[int],
    ) -> None:
        host = self._host
        started = time.perf_counter()
        total_records = sum(len(records) for _group, records, _targets in group_plans)
        safe_block_log(
            "info",
            f"[NitterTweets] 批量重推开始: groups={len(group_plans)}, records={total_records}",
        )
        try:
            for group, records, targets in group_plans:
                try:
                    await host._replay_push_history_group(group, records, targets)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    safe_block_log(
                        "error",
                        f"[NitterTweets] 批量重推分组异常，继续其余分组: group_id={group.group_id}, error={type(exc).__name__}",
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            safe_block_log(
                "error", f"[NitterTweets] 批量重推异常终止: error={type(exc).__name__}"
            )
        finally:
            host._replay_inflight_ids.difference_update(inflight_ids)
            duration_ms = (time.perf_counter() - started) * 1000
            safe_block_log(
                "info",
                f"[NitterTweets] 批量重推结束: groups={len(group_plans)}, records={total_records}, duration_ms={duration_ms:.1f}",
            )

    @translation_task
    async def replay_push_history_group(
        self,
        group: ScheduleGroup,
        records: list[PushHistoryRecord],
        targets: list[str],
    ) -> None:
        host = self._host
        started = time.perf_counter()
        # Oldest first so the merged forward reads as a conversation.
        ordered = sorted(records, key=lambda record: int(record.pushed_at or 0))
        # 按（订阅源, 来源实例）分桶：同一订阅源的记录可能来自不同实例，
        # 混在一个批次里会拿第一条的实例剥离消息中的实例链接，漏掉其余。
        batches_by_source: dict[tuple[str, str], PendingTweetBatch] = {}
        source_order: list[tuple[str, str]] = []
        for record in ordered:
            username = str(record.username or "").strip()
            if not username:
                continue
            instance = str(record.instance or "").strip()
            source_key = (username, instance)
            batch = batches_by_source.get(source_key)
            if batch is None:
                batch = PendingTweetBatch(
                    username=username,
                    instance=instance,
                    tweets=[],
                    fetched_ids=[],
                    seen_ids=[],
                )
                batches_by_source[source_key] = batch
                source_order.append(source_key)
            batch.tweets.append(copy.deepcopy(record.tweet))
        batches = [batches_by_source[source_key] for source_key in source_order]
        if not batches:
            return

        # Replay is an explicit recovery action: always send the complete
        # tweet regardless of the current group mode (same as single replay).
        group_label = host._push_group_label(group)
        omit_status_url = bool(getattr(group, "omit_status_url", True))
        hide_original_when_translated = bool(
            getattr(group, "hide_original_when_translated", False)
        )
        all_tweets = [tweet for batch in batches for tweet in batch.tweets]

        success_targets = 0
        failed_targets: dict[str, str] = {}
        try:
            try:
                await host._translate_subscription(
                    all_tweets,
                    targets[0] if targets else None,
                    enabled=group.translate_enabled,
                )
                await host.media.attach_media(all_tweets)
            except Exception as exc:
                safe_block_log(
                    "warning",
                    f"[NitterTweets] 批量重推媒体准备失败，继续发送文本: group={group.group_id}, records={len(all_tweets)}, error={type(exc).__name__}",
                )
            except BaseException:
                await host._cleanup_batch_media_many(batches)
                raise

            for target_index, target in enumerate(targets):
                try:
                    outcome = await host._send_replay_to_umo(
                        target,
                        batches,
                        group_id=group.group_id,
                        group_label=group_label,
                        omit_status_url=omit_status_url,
                        hide_original_when_translated=hide_original_when_translated,
                    )
                    delivery_error = host._delivery_history_error(outcome)
                    if host._delivery_is_complete(outcome):
                        success_targets += 1
                    else:
                        failed_targets[target] = (
                            str(getattr(outcome, "error", "") or "")
                            or delivery_error
                            or "send failed"
                        )
                except Exception as exc:
                    failed_targets[target] = str(exc)
                    safe_block_log(
                        "warning",
                        "[NitterTweets] 批量重推失败: "
                        f"group={group.group_id}, error={delivery_reason(exc)}",
                    )
                if target_index < len(targets) - 1 and group.send_target_interval > 0:
                    await asyncio.sleep(group.send_target_interval)
        finally:
            await host._cleanup_batch_media_many(batches)

        duration_ms = (time.perf_counter() - started) * 1000
        safe_block_log(
            "info",
            f"[NitterTweets] 批量重推分组完成: group_id={group.group_id}, group_type={group.group_type}, sources={len(batches)}, records={len(all_tweets)}, targets={len(targets)}, success_targets={success_targets}, failed_targets={len(failed_targets)}, duration_ms={duration_ms:.1f}",
        )
