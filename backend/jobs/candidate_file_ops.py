from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.api_tokens import (
    API_TOKEN_DELETE_REQUESTS_MANAGE_SCOPE,
    deletion_token_error,
)
from backend.core.logger import LOG
from backend.core.utils.request import describe_exception, summarize_error_message
from backend.core.workflow_locks import candidate_workflow_lock
from backend.database import async_db
from backend.database.models import (
    ApiToken,
    BackgroundJob,
    DeleteRequest,
    Movie,
    ReclaimCandidate,
    Series,
)
from backend.enums import (
    BackgroundJobPriority,
    BackgroundJobType,
    CandidateFileOpOperation,
    NotificationType,
    ProtectionRequestStatus,
)
from backend.jobs.queue import enqueue_background_job, update_background_job_payload
from backend.models.jobs import (
    CandidateFileOpJobItem,
    CandidateFileOpJobPayload,
    CandidateFileOpJobProgress,
    CandidateFileOpJobResult,
)
from backend.services.candidate_lifecycle import (
    candidate_deletion_blockers,
    candidate_scope,
)
from backend.services.notifications import (
    batch_cleanup_removal_notifications,
    media_event_context,
    notify_admins,
    notify_user,
    request_scope_label,
)
from backend.services.playback_guard import PlaybackGuard
from backend.tasks.cleanup import (
    delete_specific_candidates,
    move_specific_candidates,
    reconcile_candidate_arr_tags,
)


async def queue_candidate_file_op_job(
    *,
    operation: CandidateFileOpOperation,
    candidate_ids: list[int],
    requested_by_user_id: int | None,
    requested_by_username: str,
    requested_by_api_token_id: int | None = None,
    delete_request_id: int | None = None,
    item_labels: list[str] | None = None,
    item_label_total: int | None = None,
    item_details: list[CandidateFileOpJobItem] | None = None,
    db: AsyncSession | None = None,
) -> BackgroundJob:
    """Queues a background job to perform file operations (delete/move) on candidates."""
    payload = CandidateFileOpJobPayload(
        operation=operation,
        candidate_ids=candidate_ids,
        requested_by_user_id=requested_by_user_id,
        requested_by_username=requested_by_username,
        requested_by_api_token_id=requested_by_api_token_id,
        delete_request_id=delete_request_id,
        item_labels=item_labels or [],
        item_label_total=item_label_total,
        item_details=item_details or [],
        progress=CandidateFileOpJobProgress(
            total_items=len(candidate_ids),
        ),
    ).model_dump(mode="json")
    if db is not None:
        job = BackgroundJob(
            job_type=BackgroundJobType.CANDIDATE_FILE_OP,
            payload=payload,
            scheduled_at=datetime.now(UTC),
            priority=BackgroundJobPriority.HIGH,
        )
        db.add(job)
        await db.flush()
        return job
    job = await enqueue_background_job(
        job_type=BackgroundJobType.CANDIDATE_FILE_OP,
        payload=payload,
        priority=BackgroundJobPriority.HIGH,
    )
    if job is None:
        raise RuntimeError("Failed to queue candidate file operation")
    return job


async def _candidate_failure_reason(candidate_id: int) -> str:
    """Read back the reason the cleanup task recorded for a failed candidate."""
    async with async_db() as db:
        candidate = await db.get(ReclaimCandidate, candidate_id)
        reason = candidate.last_delete_error if candidate is not None else None
    return reason or "Failed for an unknown reason - check the logs"


async def _finalize_delete_request_job(
    *,
    delete_request_id: int,
    candidate_ids: list[int],
    succeeded: int,
    failed: int,
    fallback_error: str | None = None,
    deferred: int = 0,
) -> None:
    """Finalizes the delete request based on the results of the candidate file operation job."""
    candidate_id = candidate_ids[0] if candidate_ids else None

    async with async_db() as db:
        delete_request = await db.get(DeleteRequest, delete_request_id)
        if delete_request is None:
            return

        candidate_after = None
        if candidate_id is not None:
            candidate_result = await db.execute(
                select(ReclaimCandidate).where(ReclaimCandidate.id == candidate_id)
            )
            candidate_after = candidate_result.scalar_one_or_none()

        if deferred and candidate_after is not None:
            delete_request.playback_deferral = candidate_after.playback_deferral
            delete_request.execution_error = None
            await db.commit()
            return

        delete_request.playback_deferral = None
        successful = succeeded > 0 and failed == 0
        if successful:
            delete_request.executed_at = datetime.now(UTC)
            delete_request.execution_error = None
        else:
            delete_request.execution_error = summarize_error_message(
                (candidate_after.last_delete_error if candidate_after else None)
                or fallback_error
                or "Deletion failed",
                max_chars=500,
            )
            if not delete_request.execution_error:
                delete_request.execution_error = "Deletion failed"
            if candidate_after is not None:
                await db.delete(candidate_after)

        media = (
            await db.get(Movie, delete_request.movie_id)
            if delete_request.movie_id is not None
            else await db.get(Series, delete_request.series_id)
            if delete_request.series_id is not None
            else None
        )
        requester_id = delete_request.requested_by_user_id
        context = {
            "request_id": delete_request.id,
            "request_type": "Deletion",
            "media_title": media.title if media else "Unknown media",
            "media_year": media.year if media else None,
            "media_type": delete_request.media_type.value,
            "scope": request_scope_label(
                delete_request.target_scope,
                delete_request.season_number_snapshot,
                delete_request.episode_number_snapshot,
                delete_request.episode_name_snapshot,
            ),
            "reason": delete_request.reason,
            "admin_notes": delete_request.admin_notes,
            "error": delete_request.execution_error,
            "requested_at": delete_request.created_at,
            "executed_at": delete_request.executed_at,
            **media_event_context(media),
        }
        await db.commit()

    if successful:
        try:
            await notify_user(
                requester_id,
                NotificationType.DELETE_REQUEST_EXECUTION_SUCCEEDED,
                "Deletion Completed",
                f"Deletion completed for {context['media_title']}",
                context=context,
            )
        except Exception as e:
            LOG.error(f"Failed to notify requester of successful deletion: {e}")
    else:
        try:
            await notify_user(
                requester_id,
                NotificationType.DELETE_REQUEST_EXECUTION_FAILED,
                "Deletion Failed",
                f"Deletion failed for {context['media_title']}",
                context=context,
            )
        except Exception as e:
            LOG.error(f"Failed to notify requester of failed deletion: {e}")
        try:
            await notify_admins(
                NotificationType.ADMIN_DELETE_EXECUTION_FAILED,
                "Requested Deletion Failed",
                f"Deletion failed for {context['media_title']}",
                context=context,
            )
        except Exception as e:
            # notification delivery must never alter the recorded deletion outcome
            LOG.error(f"Failed to notify admins of failed deletion: {e}")


async def run_candidate_file_op_job(
    job_id: int,
    payload: CandidateFileOpJobPayload,
) -> dict[str, Any]:
    """Serialize candidate file operations with candidate reconciliation tasks."""
    async with batch_cleanup_removal_notifications(), candidate_workflow_lock:
        if payload.scheduled_deletion_id is not None:
            from backend.jobs.scheduled_deletions import run_scheduled_deletion

            return await run_scheduled_deletion(job_id, payload)
        if payload.requested_by_api_token_id is not None:
            async with async_db() as db:
                token = await db.get(ApiToken, payload.requested_by_api_token_id)
                error = deletion_token_error(
                    token, API_TOKEN_DELETE_REQUESTS_MANAGE_SCOPE
                )
                request = (
                    await db.get(DeleteRequest, payload.delete_request_id)
                    if payload.delete_request_id is not None
                    else None
                )
                waiting = (
                    request is not None
                    and request.status == ProtectionRequestStatus.APPROVED
                    and request.executed_at is None
                )
                candidate = (
                    await db.get(ReclaimCandidate, payload.candidate_ids[0])
                    if len(payload.candidate_ids) == 1
                    else None
                )
                candidate_ids = (
                    [candidate.id]
                    if candidate is not None
                    and candidate.delete_request_id is not None
                    and candidate.delete_request_id == payload.delete_request_id
                    else []
                )
                target_matches = bool(
                    candidate is not None
                    and len(payload.item_details) == 1
                    and payload.item_details[0].candidate_id == candidate.id
                    and payload.item_details[0].scope == candidate_scope(candidate)
                )
                if not waiting or not candidate_ids or not target_matches:
                    error = (
                        error
                        or "The approved deletion request target is no longer available"
                    )
            if error:
                if waiting and payload.delete_request_id is not None:
                    await _finalize_delete_request_job(
                        delete_request_id=payload.delete_request_id,
                        candidate_ids=candidate_ids,
                        succeeded=0,
                        failed=len(payload.candidate_ids),
                        fallback_error=error,
                    )
                count = len(payload.candidate_ids)
                progress = CandidateFileOpJobProgress(
                    total_items=count,
                    completed_items=count,
                    failed_items=count,
                    percent=100,
                )
                await update_background_job_payload(
                    job_id, {"progress": progress.model_dump(mode="json")}
                )
                return CandidateFileOpJobResult(
                    operation=payload.operation,
                    processed=count,
                    succeeded=0,
                    failed=count,
                    errors=[error],
                ).model_dump(mode="json")
        return await _run_candidate_file_op_job_unlocked(job_id, payload)


async def _run_candidate_file_op_job_unlocked(
    job_id: int,
    payload: CandidateFileOpJobPayload,
) -> dict[str, Any]:
    """Runs the candidate file operation job, performing the specified operation on each candidate
    and updating progress."""
    item_labels_by_candidate_id = {
        item.candidate_id: item.display_label for item in payload.item_details
    }
    succeeded = 0
    failed = 0
    deferred = 0
    deferrals: list[str] = []
    async with async_db() as db:
        playback_guard = await PlaybackGuard.load(db)
    completed_items = 0
    total_items = len(payload.candidate_ids)
    errors: list[str] = []

    def _record_error(label: str, reason: str) -> None:
        """Keep the per item failure reason for the job result / UI."""
        summarized = summarize_error_message(reason, max_chars=300) or reason
        errors.append(f"{label}: {summarized}")

    async def _persist_progress(
        *,
        current_item_label: str | None,
        completed: int,
        failed_count: int,
    ) -> None:
        percent = 100 if total_items == 0 else int((completed / total_items) * 100)
        progress = CandidateFileOpJobProgress(
            total_items=total_items,
            completed_items=completed,
            failed_items=failed_count,
            deferred_items=deferred,
            current_item_label=current_item_label,
            percent=min(100, max(0, percent)),
        )
        await update_background_job_payload(
            job_id,
            {"progress": progress.model_dump(mode="json")},
        )

    try:
        for index, candidate_id in enumerate(payload.candidate_ids):
            current_item_label = item_labels_by_candidate_id.get(
                candidate_id,
                f"Item {index + 1} of {total_items}",
            )
            await _persist_progress(
                current_item_label=current_item_label,
                completed=completed_items,
                failed_count=failed,
            )

            async with async_db() as db:
                candidate = await db.get(ReclaimCandidate, candidate_id)
                # Jobs queued before the migration carry this link in their payload.
                if candidate is not None and payload.delete_request_id is not None:
                    candidate.delete_request_id = payload.delete_request_id
                    await db.commit()
                linked_request_id = candidate.delete_request_id if candidate else None
                blockers = (
                    await candidate_deletion_blockers(db, candidate)
                    if candidate is not None
                    else []
                )
            if "protected" in blockers:
                LOG.warning(
                    f"Skipping protected candidate {candidate_id} during manual "
                    f"{payload.operation.value} operation"
                )
                _record_error(
                    current_item_label, "Skipped because the item is protected"
                )
                failed += 1
                completed_items += 1
                await _persist_progress(
                    current_item_label=current_item_label,
                    completed=completed_items,
                    failed_count=failed,
                )
                continue

            if payload.operation is CandidateFileOpOperation.DELETE:
                item_result = await delete_specific_candidates(
                    [candidate_id],
                    approved_by=payload.requested_by_username,
                    playback_guard=playback_guard,
                )
            elif payload.operation is CandidateFileOpOperation.MOVE:
                item_result = await move_specific_candidates(
                    [candidate_id],
                    approved_by=payload.requested_by_username,
                    playback_guard=playback_guard,
                )
            else:
                raise ValueError(
                    f"Unsupported candidate file operation: {payload.operation}"
                )

            item_succeeded, item_failed = item_result
            item_deferred = getattr(item_result, "deferred", 0)
            if item_deferred:
                deferred += item_deferred
                deferrals.extend(
                    f"{current_item_label}: {detail['message']}"
                    for detail in item_result.deferrals.values()
                )
            if item_succeeded == 0 and item_failed == 0 and not item_deferred:
                # a prior cascading delete/move may already have removed this candidate.
                item_succeeded = 1

            if item_failed:
                _record_error(
                    current_item_label,
                    await _candidate_failure_reason(candidate_id),
                )

            if (
                linked_request_id is not None
                and payload.delete_request_id is None
                and payload.scheduled_deletion_id is None
            ):
                await _finalize_delete_request_job(
                    delete_request_id=linked_request_id,
                    candidate_ids=[candidate_id],
                    succeeded=item_succeeded,
                    failed=item_failed,
                    deferred=item_deferred,
                )

            succeeded += item_succeeded
            failed += item_failed
            completed_items += 1
            await _persist_progress(
                current_item_label=current_item_label,
                completed=completed_items,
                failed_count=failed,
            )
    except Exception as exc:
        await _persist_progress(
            current_item_label=None,
            completed=completed_items,
            failed_count=failed,
        )
        if (
            payload.delete_request_id is not None
            and payload.scheduled_deletion_id is None
        ):
            await _finalize_delete_request_job(
                delete_request_id=payload.delete_request_id,
                candidate_ids=payload.candidate_ids,
                succeeded=succeeded,
                failed=max(failed, len(payload.candidate_ids) - completed_items),
                fallback_error=describe_exception(exc),
            )
        raise
    finally:
        # unmonitor-only and move leave the item in the arr, so candidates this
        # job removed must lose their managed tag now. A run that removed
        # nothing changed no candidacy and needs no arr round trip.
        if succeeded:
            await reconcile_candidate_arr_tags(
                f"manual candidate {payload.operation.value}"
            )

    await _persist_progress(
        current_item_label=None,
        completed=completed_items,
        failed_count=failed,
    )
    result = CandidateFileOpJobResult(
        operation=payload.operation,
        processed=total_items,
        succeeded=succeeded,
        failed=failed,
        errors=errors,
        deferred=deferred,
        deferrals=deferrals,
    )

    if payload.delete_request_id is not None and payload.scheduled_deletion_id is None:
        await _finalize_delete_request_job(
            delete_request_id=payload.delete_request_id,
            candidate_ids=payload.candidate_ids,
            succeeded=succeeded,
            failed=failed,
            deferred=deferred,
        )

    return result.model_dump(mode="json")
