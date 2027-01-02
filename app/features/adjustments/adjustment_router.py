from typing import Annotated, Literal

from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse

from app.features.adjustments.adjustment_schemas import (
    AdjustmentAttachmentResponse,
    AdjustmentRequestCreate,
    AdjustmentRequestResponse,
    AdjustmentReviewRequest,
    AdjustmentWaiverCreate,
    TeamAdjustmentSummaryResponse,
)
from app.features.adjustments.adjustment_service import AdjustmentService
from app.features.users.user_models import User
from app.shared import deps
from app.shared.enums import AdjustmentStatus, AdjustmentType
from app.shared.openapi_responses import (
    BAD_REQUEST_RESPONSE,
    CRUD_RESPONSES,
    FORBIDDEN_RESPONSE,
    NOT_FOUND_RESPONSE,
    UNAUTHORIZED_RESPONSE,
)
from app.shared.validation import Month, Year

router = APIRouter(responses={**UNAUTHORIZED_RESPONSE})


@router.post(
    "/",
    status_code=status.HTTP_201_CREATED,
    responses={**BAD_REQUEST_RESPONSE},
)
async def create_adjustment_request(
        request_in: AdjustmentRequestCreate,
        service: Annotated[AdjustmentService, Depends()],
        current_user: Annotated[User, Depends(deps.get_current_active_user)],
) -> AdjustmentRequestResponse:
    return await service.create_adjustment_request(user_id=current_user.id, obj_in=request_in)


@router.post(
    "/admin/waive",
    status_code=status.HTTP_201_CREATED,
    responses={**BAD_REQUEST_RESPONSE, **FORBIDDEN_RESPONSE},
)
async def waive_absence_admin(
        waiver_in: AdjustmentWaiverCreate,
        service: Annotated[AdjustmentService, Depends()],
        current_user: Annotated[User, Depends(deps.get_current_manager)],
) -> AdjustmentRequestResponse:
    return await service.create_manager_waiver(waiver_in=waiver_in, manager_id=current_user.id)


@router.get(
    "/summary-by-user",
    response_model=TeamAdjustmentSummaryResponse,
    responses={**FORBIDDEN_RESPONSE},
)
async def read_adjustments_summary_by_user(
        service: Annotated[AdjustmentService, Depends()],
        current_user: Annotated[User, Depends(deps.get_current_supervisor)],
        adjustment_type: AdjustmentType | None = None,
        include_inactive: bool = False,
) -> TeamAdjustmentSummaryResponse:
    return await service.get_summary_by_user(
        adjustment_type=adjustment_type,
        include_inactive=include_inactive,
    )


@router.post(
    "/{id}/attachments",
    status_code=status.HTTP_201_CREATED,
    responses={**BAD_REQUEST_RESPONSE, **CRUD_RESPONSES},
)
async def upload_adjustment_attachment(
        id: int,
        file: Annotated[UploadFile, File(...)],
        service: Annotated[AdjustmentService, Depends()],
        current_user: Annotated[User, Depends(deps.get_current_active_user)],
) -> AdjustmentAttachmentResponse:
    return await service.upload_attachment(request_id=id, file=file, user_id=current_user.id)


@router.get(
    "/{id}/download",
    response_class=FileResponse,
    responses={**FORBIDDEN_RESPONSE, **NOT_FOUND_RESPONSE},
)
async def download_adjustment_attachment(
        id: int,
        service: Annotated[AdjustmentService, Depends()],
        current_user: Annotated[User, Depends(deps.get_current_active_user)],
) -> FileResponse:
    safe_file_path, filename = await service.get_attachment_file_path(
        adjustment_id=id, current_user=current_user
    )
    return FileResponse(
        path=safe_file_path,
        filename=filename,
        media_type="application/octet-stream",
    )


@router.get("", responses={**FORBIDDEN_RESPONSE})
async def read_adjustments(
        service: Annotated[AdjustmentService, Depends()],
        current_user: Annotated[User, Depends(deps.get_current_active_user)],
        scope: Literal["mine", "team"] = "mine",
        skip: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 100,
        month: Month | None = None,
        year: Year | None = None,
        status: Annotated[str | None, Query(pattern="^(?i)(PENDING|APPROVED|REJECTED|NOT_PENDING)$")] = None,
        order_by: Annotated[str, Query(pattern="^(created_at|target_date)$")] = "created_at",
        order_direction: Annotated[str, Query(pattern="^(asc|desc)$")] = "desc",
        user_id: Annotated[int | None, Query(ge=1)] = None,
        adjustment_type: AdjustmentType | None = None,
) -> list[AdjustmentRequestResponse]:
    return await service.list_adjustments(
        current_user=current_user, scope=scope, skip=skip, limit=limit,
        month=month, year=year, status=status, order_by=order_by, order_direction=order_direction,
        user_id=user_id, adjustment_type=adjustment_type,
    )


@router.put(
    "/{id}/review",
    responses={**BAD_REQUEST_RESPONSE, **CRUD_RESPONSES},
)
async def review_adjustment(
        id: int,
        body: AdjustmentReviewRequest,
        service: Annotated[AdjustmentService, Depends()],
        current_user: Annotated[User, Depends(deps.get_current_supervisor)],
) -> AdjustmentRequestResponse:
    return await service.review_adjustment(
        request_id=id, manager_id=current_user.id, review=body, reviewer_role=current_user.role,
    )


@router.delete(
    "/{id}",
    responses={**BAD_REQUEST_RESPONSE, **CRUD_RESPONSES},
)
async def delete_adjustment(
        id: int,
        reason: Annotated[str, Query(..., min_length=5, description="Justificativa para a exclusão")],
        service: Annotated[AdjustmentService, Depends()],
        current_user: Annotated[User, Depends(deps.get_current_manager)],
) -> dict[str, str]:
    await service.delete_adjustment(adjustment_id=id, manager_id=current_user.id, reason=reason)
    return {"status": "success"}


@router.put(
    "/admin/{id}/revert-status",
    responses={**BAD_REQUEST_RESPONSE, **CRUD_RESPONSES},
)
async def admin_revert_adjustment_status(
        id: int,
        status: Annotated[AdjustmentStatus, Body(..., embed=True)],
        comment: Annotated[str, Body(..., embed=True)],
        service: Annotated[AdjustmentService, Depends()],
        current_user: Annotated[User, Depends(deps.get_current_maintainer)],
        approved_amount_minutes: Annotated[int | None, Body(embed=True, ge=0)] = None,
) -> AdjustmentRequestResponse:
    return await service.revert_adjustment_status(
        request_id=id,
        manager_id=current_user.id,
        new_status=status,
        comment=comment,
        approved_amount_minutes=approved_amount_minutes,
    )
