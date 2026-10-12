"""One step of the moderation worker: take a pending post, check it, record
the answer. The loop around it is src/jobs/moderation_worker.py."""
from __future__ import annotations

from loguru import logger

from src.repositories.discussion_repository import DEFAULT_LEASE, DiscussionRepository
from src.services.discussion_moderation import ModerationClassifier, ModerationError
from src.services.discussion_service import DiscussionService


def subject_of(entity_type: str, label: str, thread_title: str | None = None) -> str:
    """What the post is about, for the model: an insult and a remark about a
    contract read differently once it knows it is on a contract's page."""
    subject = f'{entity_type} "{label}"' if label else entity_type
    if thread_title:
        subject += f', in the thread "{thread_title}"'
    return subject


async def run_once(repo: DiscussionRepository, service: DiscussionService,
                   classifier: ModerationClassifier) -> bool:
    """Check the oldest due post. False when there was nothing to check."""
    claimed = await repo.claim_next(DEFAULT_LEASE)
    if claimed is None:
        return False
    post, thread = claimed
    if post.is_opening:
        title, subject = thread.title, subject_of(thread.entity_type, thread.entity_label)
    else:
        title = ""
        subject = subject_of(thread.entity_type, thread.entity_label, thread.title)
    try:
        verdict = await classifier.classify(post.body_md, title=title, subject=subject)
    except ModerationError as exc:
        logger.warning("moderation check of post {} failed (attempt {}): {}",
                       post.id, post.attempts, exc)
        await service.record_failure(post, str(exc))
        return True
    await service.apply_verdict(post, verdict)
    logger.info("post {}: {} {} in {} ms", post.id, verdict.verdict,
                ",".join(verdict.categories) or "-", verdict.ms)
    return True
