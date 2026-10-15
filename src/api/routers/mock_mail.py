"""The e2e mailbox: a Brevo-shaped stand-in where MAIL_MOCK is set.

MailService posts the exact JSON it sends Brevo in production to
``POST /mock-mail/v3/smtp/email`` here instead (``MAIL_MOCK_URL``), and the
e2e suite reads what arrived with ``GET /mock-mail/messages?to=``. The flows
a person depends on — confirming an address, recovering a password — are
then exercised end to end in testing and staging, down to the link in the
mail, with production's code changed only in where it posts.

Mounted only where MAIL_MOCK is set (``enabled()``). The mailbox holds live
reset links, so it must never answer on a public host: fontem-web's nginx
returns 404 for /capi/mock-mail, and the e2e Job reads it through the
cluster Service. Messages are kept for a day.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import uuid4

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.infra.postgres.models import MockMailMessageModel
from src.services.mail_service import mock_mail_enabled

router = APIRouter(prefix="/mock-mail", tags=["mock-mail"], include_in_schema=False)

_KEEP = timedelta(hours=24)


def enabled() -> bool:
    """Whether the mailbox exists in this environment at all."""
    return mock_mail_enabled()


class _Address(BaseModel):
    email: str
    name: str = ""


class BrevoEmail(BaseModel):
    """The fields of Brevo's ``POST /v3/smtp/email`` that MailService sends.
    Unknown fields are accepted, as Brevo would."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    sender: _Address
    to: list[_Address] = Field(min_length=1)
    subject: str = ""
    html_content: str = Field("", alias="htmlContent")
    text_content: str = Field("", alias="textContent")
    reply_to: _Address | None = Field(None, alias="replyTo")


@router.post("/v3/smtp/email", status_code=201)
@inject
async def receive(body: BrevoEmail, *, session: FromDishka[AsyncSession]) -> dict:
    """Store one message per recipient; answer the way Brevo does."""
    now = datetime.now(timezone.utc)
    await session.execute(
        delete(MockMailMessageModel).where(MockMailMessageModel.created_at < now - _KEEP))
    ids = []
    for rcpt in body.to:
        row = MockMailMessageModel(
            id=str(uuid4()), to_email=rcpt.email.strip().lower(),
            from_email=body.sender.email, from_name=body.sender.name,
            reply_to=body.reply_to.email if body.reply_to else "",
            subject=body.subject, text_body=body.text_content, html_body=body.html_content,
            created_at=now,
        )
        session.add(row)
        ids.append(row.id)
    await session.commit()
    return {"messageId": f"<{ids[0]}@mock-mail>"}


@router.get("/messages")
@inject
async def messages(
    to: Annotated[str, Query(min_length=3, description="Recipient address.")],
    *,
    session: FromDishka[AsyncSession],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[dict]:
    """What arrived for one recipient, newest first."""
    rows = (await session.execute(
        select(MockMailMessageModel)
        .where(MockMailMessageModel.to_email == to.strip().lower())
        .order_by(MockMailMessageModel.created_at.desc())
        .limit(limit)
    )).scalars().all()
    return [
        {
            "id": r.id,
            "created_at": r.created_at.isoformat(),
            "to": r.to_email,
            "from": {"email": r.from_email, "name": r.from_name},
            "reply_to": r.reply_to,
            "subject": r.subject,
            "text": r.text_body,
            "html": r.html_body,
        }
        for r in rows
    ]
