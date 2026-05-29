from datetime import datetime, timezone
import hashlib
from fastapi import APIRouter, Depends, Header, HTTPException
from sqlmodel import Session, select
from ..config import get_settings
from ..db import get_session
from ..models import Draft, DraftStatus, AuditLog, PublishMode
from ..schemas import ApproveDraftRequest, RejectDraftRequest, EditDraftRequest
from ..services.meta_client import MetaClient, MetaClientError
from ..services.media_validation import MediaValidationError, validate_page_post_media

router = APIRouter(prefix="/approvals", tags=["approvals"])

def require_internal_auth(x_meta_bridge_key: str | None = Header(default=None)):
    if x_meta_bridge_key != get_settings().meta_bridge_internal_api_key:
        raise HTTPException(status_code=401, detail="Unauthorized")

@router.get("/drafts", dependencies=[Depends(require_internal_auth)])
async def list_drafts(status: DraftStatus = DraftStatus.needs_review, session: Session = Depends(get_session)):
    return session.exec(select(Draft).where(Draft.status == status).order_by(Draft.created_at.desc())).all()

@router.get("/drafts/{draft_id}", dependencies=[Depends(require_internal_auth)])
async def get_draft(draft_id: int, session: Session = Depends(get_session)):
    draft = session.get(Draft, draft_id)
    if not draft: raise HTTPException(status_code=404, detail="Draft not found")
    return draft

@router.get("/drafts/{draft_id}/history", dependencies=[Depends(require_internal_auth)])
async def get_draft_history(draft_id: int, session: Session = Depends(get_session)):
    draft = session.get(Draft, draft_id)
    if not draft: raise HTTPException(status_code=404, detail="Draft not found")
    return session.exec(select(AuditLog).where(AuditLog.draft_id == draft_id).order_by(AuditLog.created_at.desc())).all()

@router.post("/drafts/{draft_id}/edit", dependencies=[Depends(require_internal_auth)])
async def edit_draft(draft_id: int, req: EditDraftRequest, session: Session = Depends(get_session)):
    draft = session.get(Draft, draft_id)
    if not draft: raise HTTPException(status_code=404, detail="Draft not found")
    if draft.status not in {DraftStatus.needs_review, DraftStatus.approved, DraftStatus.failed}:
        raise HTTPException(status_code=409, detail=f"Draft cannot be edited in status {draft.status.value}")
    if req.draft_text is not None:
        draft.draft_text = req.draft_text
    if req.sources is not None:
        draft.sources = req.sources
    if req.media_attachments is not None:
        try:
            draft.media_attachments = validate_page_post_media([m.model_dump(exclude_none=True) for m in req.media_attachments], req.media_required if req.media_required is not None else draft.media_required) if draft.channel.value == "page_post" else []
        except MediaValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    if req.media_required is not None:
        draft.media_required = req.media_required
    if req.publish_mode is not None:
        draft.publish_mode = req.publish_mode
    if req.scheduled_publish_time is not None:
        draft.scheduled_publish_time = req.scheduled_publish_time
    if draft.status == DraftStatus.approved:
        draft.status = DraftStatus.needs_review
        draft.approved_by = None
        draft.approved_at = None
    session.add(draft)
    session.add(AuditLog(page_context=draft.page_context, actor=req.edited_by, action="draft.edited", draft_id=draft.id, event_id=draft.source_event_id, details={"publish_mode": draft.publish_mode.value, "scheduled_publish_time": draft.scheduled_publish_time.isoformat() if draft.scheduled_publish_time else None, "status": draft.status.value}))
    session.commit(); session.refresh(draft)
    return draft

@router.post("/drafts/{draft_id}/approve", dependencies=[Depends(require_internal_auth)])
async def approve_draft(draft_id: int, req: ApproveDraftRequest, session: Session = Depends(get_session)):
    draft = session.get(Draft, draft_id)
    if not draft: raise HTTPException(status_code=404, detail="Draft not found")
    if req.edited_text: draft.draft_text = req.edited_text
    if req.publish_mode is not None: draft.publish_mode = req.publish_mode
    if req.scheduled_publish_time is not None: draft.scheduled_publish_time = req.scheduled_publish_time
    draft.status = DraftStatus.approved; draft.approved_by = req.approved_by; draft.approved_at = datetime.now(timezone.utc)
    text_hash = hashlib.sha256(draft.draft_text.encode("utf-8")).hexdigest()[:16]
    session.add(draft); session.add(AuditLog(page_context=draft.page_context, actor=req.approved_by, action="draft.approved", draft_id=draft.id, event_id=draft.source_event_id, details={"channel": draft.channel.value, "risk_level": draft.risk_level.value, "publish_mode": draft.publish_mode.value, "scheduled_publish_time": draft.scheduled_publish_time.isoformat() if draft.scheduled_publish_time else None, "text_hash": text_hash}))
    session.commit(); session.refresh(draft)
    return draft

@router.post("/drafts/{draft_id}/reject", dependencies=[Depends(require_internal_auth)])
async def reject_draft(draft_id: int, req: RejectDraftRequest, session: Session = Depends(get_session)):
    draft = session.get(Draft, draft_id)
    if not draft: raise HTTPException(status_code=404, detail="Draft not found")
    draft.status = DraftStatus.rejected; draft.rejection_reason = req.reason
    session.add(draft); session.add(AuditLog(page_context=draft.page_context, actor=req.rejected_by, action="draft.rejected", draft_id=draft.id, event_id=draft.source_event_id, details={"reason": req.reason}))
    session.commit(); session.refresh(draft)
    return draft

@router.post("/drafts/{draft_id}/publish", dependencies=[Depends(require_internal_auth)])
async def publish_approved_draft(draft_id: int, session: Session = Depends(get_session)):
    draft = session.get(Draft, draft_id)
    if not draft: raise HTTPException(status_code=404, detail="Draft not found")
    if draft.status != DraftStatus.approved or not draft.approved_by: raise HTTPException(status_code=403, detail="Draft must be approved by a human before publishing")
    try:
        if draft.channel.value == "messenger":
            if not draft.recipient_psid: raise HTTPException(status_code=400, detail="Missing recipient_psid")
            meta_response = await MetaClient().send_messenger_message(draft.page_context, draft.recipient_psid, draft.draft_text)
            draft.status = DraftStatus.sent
        elif draft.channel.value == "comment":
            if not draft.target_object_id: raise HTTPException(status_code=400, detail="Missing comment target_object_id")
            meta_response = await MetaClient().reply_to_comment(draft.page_context, draft.target_object_id, draft.draft_text)
            draft.status = DraftStatus.published
        elif draft.channel.value == "page_post":
            try:
                media_attachments = validate_page_post_media(draft.media_attachments or [], draft.media_required)
            except MediaValidationError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            meta_response = await MetaClient().publish_page_post_with_media(draft.page_context, draft.draft_text, media_attachments, draft.publish_mode, draft.scheduled_publish_time)
            draft.status = DraftStatus.approved if draft.publish_mode == PublishMode.validation_only else DraftStatus.scheduled if draft.publish_mode == PublishMode.scheduled else DraftStatus.published
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported draft channel: {draft.channel}")
    except MetaClientError as exc:
        draft.status = DraftStatus.failed; session.add(draft); session.commit(); raise HTTPException(status_code=502, detail=str(exc))
    draft.meta_response = meta_response
    if draft.publish_mode != PublishMode.validation_only:
        draft.published_at = datetime.now(timezone.utc)
    action = "draft.validated" if draft.publish_mode == PublishMode.validation_only else "draft.scheduled" if draft.publish_mode == PublishMode.scheduled else f"draft.{draft.status.value}"
    session.add(draft); session.add(AuditLog(page_context=draft.page_context, actor=draft.approved_by, action=action, draft_id=draft.id, event_id=draft.source_event_id, details={"meta_response": meta_response, "publish_mode": draft.publish_mode.value, "scheduled_publish_time": draft.scheduled_publish_time.isoformat() if draft.scheduled_publish_time else None}))
    session.commit(); session.refresh(draft)
    return draft
