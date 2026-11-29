from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.auth import SESSION_COOKIE, SESSION_LIFETIME, AuthService, Session
from app.db import Database
from app.instances import ApplicationError, InstanceService, view_dict
from app.logs import LogBuffer
from app.matching import MatchingService
from app.passkeys import PasskeyService
from app.prowlarr import ProwlarrService
from app.registrations import RegistrationService
from app.search import SearchService
from app.submissions import SubmissionService

PositiveId = Annotated[int, Field(strict=True, gt=0)]
CategoryId = Annotated[int, Field(strict=True, ge=0)]


class CreateInstanceRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    connector_id: str
    alias: str = Field(min_length=1, max_length=80)
    base_url: str = Field(min_length=1)
    api_key: str = Field(min_length=1)
    enabled: bool = True


class UpdateConnectorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool


class UpdateInstanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    alias: str | None = Field(default=None, min_length=1, max_length=80)
    base_url: str | None = Field(default=None, min_length=1)
    api_key: str | None = Field(default=None, min_length=1)
    enabled: StrictBool | None = None


class LoginRequest(BaseModel):
    password: str = Field(min_length=1)


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1)
    new_password: str = Field(min_length=8)
    confirm_password: str = Field(min_length=8)


class PasskeyRegisterVerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    challenge_id: str = Field(min_length=1)
    credential: dict[str, Any]
    name: str | None = Field(default=None, max_length=80)


class PasskeyLoginVerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    challenge_id: str = Field(min_length=1)
    credential: dict[str, Any]


class RenamePasskeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=80)


class PutProwlarrRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    base_url: str = Field(min_length=1)
    api_key: str | None = Field(default=None, min_length=1)


class CheckProwlarrRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateProwlarrApplicationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instance_id: str = Field(min_length=1)
    sync_level: str
    full_sync_confirmed: StrictBool = False


class ManagedSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    instance_id: str = Field(min_length=1)
    query: str = Field(min_length=1, max_length=500)
    indexer_ids: list[PositiveId] = Field(default_factory=list, max_length=100)


class DirectSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    query: str = Field(min_length=1, max_length=500)
    category_ids: list[CategoryId] = Field(default_factory=list, max_length=100)
    indexer_ids: list[PositiveId] = Field(default_factory=list, max_length=100)


class ManagedSubmissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_id: UUID
    candidate_id: str = Field(min_length=1)
    canonical_id: str = Field(min_length=1)
    root_folder_id: PositiveId
    quality_profile_id: PositiveId
    metadata_profile_id: PositiveId | None = None


class RegistrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    candidate_id: str = Field(min_length=1)
    canonical_id: str = Field(min_length=1)
    root_folder_id: PositiveId
    quality_profile_id: PositiveId
    metadata_profile_id: PositiveId | None = None
    search_on_add: StrictBool = False


class DirectSubmissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_id: UUID
    candidate_id: str = Field(min_length=1)


class FallbackSubmissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_id: UUID
    candidate_id: str | None = Field(default=None, min_length=1)
    parent_request_id: UUID | None = None


class ResubmitSubmissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    duplicate_risk_confirmed: StrictBool


def create_router(
    service: InstanceService,
    prowlarr: ProwlarrService,
    search: SearchService,
    matching: MatchingService,
    registrations: RegistrationService,
    submissions: SubmissionService,
    auth: AuthService,
    database: Database,
    log_buffer: LogBuffer | None = None,
    passkeys: PasskeyService | None = None,
    *,
    secure_cookies: bool = True,
) -> APIRouter:
    router = APIRouter(prefix="/api/v1")
    protected = APIRouter(dependencies=[Depends(auth.authenticate)])

    @router.post("/auth/login")
    def login(payload: LoginRequest, request: Request, response: Response) -> dict[str, object]:
        client_address = request.client.host if request.client else "unknown"
        session_id, session = auth.login(payload.password, client_address)
        response.set_cookie(
            SESSION_COOKIE,
            session_id,
            max_age=int(SESSION_LIFETIME.total_seconds()),
            secure=secure_cookies,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return {"authenticated": True, "csrf_token": session.csrf_token}

    @router.post("/auth/passkeys/login/options")
    def passkey_login_options(request: Request) -> dict[str, object]:
        assert passkeys is not None
        return passkeys.begin_authentication(request)

    @router.post("/auth/passkeys/login/verify")
    def passkey_login_verify(
        payload: PasskeyLoginVerifyRequest, request: Request, response: Response
    ) -> dict[str, object]:
        assert passkeys is not None
        client_address = request.client.host if request.client else "unknown"
        session_id, session = passkeys.finish_authentication(
            payload.challenge_id, payload.credential, client_address
        )
        response.set_cookie(
            SESSION_COOKIE,
            session_id,
            max_age=int(SESSION_LIFETIME.total_seconds()),
            secure=secure_cookies,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return {"authenticated": True, "csrf_token": session.csrf_token}

    @protected.get("/auth/session")
    def session(request: Request) -> dict[str, object]:
        current: Session = request.state.auth_session
        return {"authenticated": True, "csrf_token": current.csrf_token}

    @protected.post("/auth/logout", status_code=204)
    def logout(request: Request, response: Response) -> None:
        auth.logout(request)
        response.delete_cookie(
            SESSION_COOKIE,
            secure=secure_cookies,
            httponly=True,
            samesite="strict",
            path="/",
        )

    @protected.post("/auth/password")
    def change_password(
        payload: ChangePasswordRequest, request: Request, response: Response
    ) -> dict[str, object]:
        session_id, session = auth.change_password(
            request,
            payload.current_password,
            payload.new_password,
            payload.confirm_password,
        )
        response.set_cookie(
            SESSION_COOKIE,
            session_id,
            max_age=int(SESSION_LIFETIME.total_seconds()),
            secure=secure_cookies,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return {"authenticated": True, "csrf_token": session.csrf_token}

    @protected.get("/auth/passkeys")
    def list_passkeys(request: Request) -> dict[str, object]:
        assert passkeys is not None
        return passkeys.list_passkeys(request)

    @protected.post("/auth/passkeys/register/options")
    def passkey_register_options(request: Request) -> dict[str, object]:
        assert passkeys is not None
        return passkeys.begin_registration(request, request.cookies[SESSION_COOKIE])

    @protected.post("/auth/passkeys/register/verify", status_code=201)
    def passkey_register_verify(
        payload: PasskeyRegisterVerifyRequest, request: Request
    ) -> dict[str, object]:
        assert passkeys is not None
        return passkeys.finish_registration(
            request.cookies[SESSION_COOKIE],
            payload.challenge_id,
            payload.credential,
            payload.name,
        )

    @protected.patch("/auth/passkeys/{credential_id}")
    def rename_passkey(
        credential_id: str, payload: RenamePasskeyRequest
    ) -> dict[str, object]:
        assert passkeys is not None
        return passkeys.rename_passkey(credential_id, payload.name)

    @protected.delete("/auth/passkeys/{credential_id}", status_code=204)
    def delete_passkey(credential_id: str) -> None:
        assert passkeys is not None
        passkeys.delete_passkey(credential_id)

    @protected.get("/connectors")
    def list_connectors() -> list[dict[str, object]]:
        return service.list_connectors()

    @protected.patch("/connectors/{connector_id}")
    def update_connector(
        connector_id: str, payload: UpdateConnectorRequest
    ) -> dict[str, object]:
        return service.set_connector_enabled(connector_id, payload.enabled)

    @protected.get("/instances")
    def list_instances() -> list[dict[str, object]]:
        return [view_dict(view) for view in service.list_instances()]

    @protected.post("/instances", status_code=201)
    async def create_instance(
        payload: CreateInstanceRequest, response: Response
    ) -> dict[str, object]:
        view = await service.register(**payload.model_dump())
        prowlarr_sync = await prowlarr.ensure_application_for_instance(view.instance_id)
        response.headers["X-Prowlarr-Sync"] = str(prowlarr_sync["status"])
        return view_dict(view)

    @protected.patch("/instances/{instance_id}")
    async def update_instance(
        instance_id: str, payload: UpdateInstanceRequest
    ) -> dict[str, object]:
        supplied = payload.model_dump(exclude_unset=True)
        if not supplied or any(value is None for value in supplied.values()):
            raise ApplicationError("VALIDATION_ERROR", "The request is invalid.", 422)
        return view_dict(await service.update(instance_id, supplied))

    @protected.post("/instances/{instance_id}/check")
    async def check_instance(instance_id: str) -> dict[str, str]:
        return await service.check(instance_id)

    @protected.delete("/instances/{instance_id}", status_code=204)
    def delete_instance(instance_id: str) -> None:
        service.delete(instance_id)

    @protected.get("/prowlarr")
    def get_prowlarr() -> dict[str, object]:
        return prowlarr.view()

    @protected.put("/prowlarr")
    async def put_prowlarr(payload: PutProwlarrRequest) -> dict[str, object]:
        supplied = payload.model_dump(exclude_unset=True)
        if any(value is None for value in supplied.values()):
            raise ApplicationError("VALIDATION_ERROR", "The request is invalid.", 422)
        return await prowlarr.configure(payload.base_url, payload.api_key)

    @protected.post("/prowlarr/check")
    async def check_prowlarr(
        _payload: CheckProwlarrRequest | None = None,
    ) -> dict[str, str]:
        return await prowlarr.check()

    @protected.get("/prowlarr/applications")
    async def list_prowlarr_applications() -> list[dict[str, object]]:
        return await prowlarr.list_applications()

    @protected.post("/prowlarr/applications", status_code=201)
    async def create_prowlarr_application(
        payload: CreateProwlarrApplicationRequest,
    ) -> dict[str, object]:
        return await prowlarr.create_application(**payload.model_dump())

    @protected.delete("/prowlarr/applications/{application_id}", status_code=204)
    async def delete_prowlarr_application(application_id: int) -> None:
        await prowlarr.delete_application(application_id)

    @protected.get("/instances/{instance_id}/registration-settings")
    async def registration_settings(instance_id: str) -> dict[str, object]:
        return await matching.registration_settings(instance_id)

    @protected.post("/search/managed")
    async def managed_search(
        payload: ManagedSearchRequest, request: Request
    ) -> list[dict[str, object]]:
        return await search.managed(
            request.cookies[SESSION_COOKIE], **payload.model_dump()
        )

    @protected.post("/search/direct")
    async def direct_search(
        payload: DirectSearchRequest, request: Request
    ) -> list[dict[str, object]]:
        return await search.direct(
            request.cookies[SESSION_COOKIE], **payload.model_dump()
        )

    @protected.post("/candidates/{candidate_id}/matches")
    async def candidate_matches(
        candidate_id: str, request: Request
    ) -> list[dict[str, object]]:
        return await matching.matches(request.cookies[SESSION_COOKIE], candidate_id)

    @protected.post("/candidates/{candidate_id}/reject")
    def reject_candidate_matches(
        candidate_id: str, request: Request
    ) -> dict[str, object]:
        return search.reject_matches(request.cookies[SESSION_COOKIE], candidate_id)

    @protected.post("/registrations", status_code=204)
    async def confirm_registration(
        payload: RegistrationRequest, request: Request
    ) -> None:
        await registrations.confirm(
            request.cookies[SESSION_COOKIE], **payload.model_dump()
        )

    @protected.post("/submissions/managed", status_code=202)
    async def confirm_managed_submission(
        payload: ManagedSubmissionRequest, request: Request
    ) -> dict[str, object]:
        values = payload.model_dump()
        values["request_id"] = str(payload.request_id)
        return await submissions.confirm_managed(
            request.cookies[SESSION_COOKIE], **values
        )

    @protected.post("/submissions/direct", status_code=202)
    async def confirm_direct_submission(
        payload: DirectSubmissionRequest, request: Request
    ) -> dict[str, object]:
        return await submissions.confirm_direct(
            request.cookies[SESSION_COOKIE],
            str(payload.request_id),
            payload.candidate_id,
        )

    @protected.post("/submissions/fallback", status_code=202)
    async def confirm_fallback_submission(
        payload: FallbackSubmissionRequest, request: Request
    ) -> dict[str, object]:
        return await submissions.confirm_fallback(
            request.cookies[SESSION_COOKIE],
            str(payload.request_id),
            payload.candidate_id,
            str(payload.parent_request_id) if payload.parent_request_id else None,
        )

    @protected.get("/submissions")
    def list_submissions() -> list[dict[str, object]]:
        return submissions.list()

    @protected.get("/submissions/{request_id}")
    def get_submission(request_id: UUID) -> dict[str, object]:
        return submissions.get(str(request_id))

    @protected.post("/submissions/{request_id}/cancel")
    def cancel_submission(request_id: UUID) -> dict[str, object]:
        return submissions.cancel(str(request_id))

    @protected.post("/submissions/{request_id}/mark-submitted")
    def mark_submission_submitted(request_id: UUID) -> dict[str, object]:
        return submissions.mark_submitted(str(request_id))

    @protected.post("/submissions/{request_id}/reconcile")
    async def reconcile_submission(request_id: UUID) -> dict[str, object]:
        return await submissions.reconcile(str(request_id))

    @protected.post("/submissions/{request_id}/resubmit", status_code=202)
    def resubmit_submission(
        request_id: UUID, payload: ResubmitSubmissionRequest
    ) -> dict[str, object]:
        return submissions.resubmit(
            str(request_id),
            str(payload.request_id),
            payload.duplicate_risk_confirmed,
        )

    @protected.get("/audit-events")
    def list_audit_events(
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> list[dict[str, object]]:
        return database.list_audit_events(limit)

    @protected.get("/logs")
    def list_logs(
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> list[dict[str, str]]:
        if log_buffer is None:
            return []
        return log_buffer.entries(limit)

    router.include_router(protected)
    return router


def application_error_handler(request: Request, error: ApplicationError) -> JSONResponse:
    request_id = request.headers.get("X-Request-Id", str(uuid4()))
    return JSONResponse(
        status_code=error.status_code,
        content={"code": error.code, "message": error.message, "request_id": request_id},
    )


def request_validation_error_handler(
    request: Request, _error: RequestValidationError
) -> JSONResponse:
    request_id = request.headers.get("X-Request-Id", str(uuid4()))
    return JSONResponse(
        status_code=422,
        content={
            "code": "VALIDATION_ERROR",
            "message": "The request is invalid.",
            "request_id": request_id,
        },
    )

