from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
from cryptography.exceptions import InvalidTag
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api import (
    application_error_handler,
    create_router,
    request_validation_error_handler,
)
from app.auth import AuthService
from app.config import Settings
from app.crypto import ApiKeyCipher
from app.db import Database
from app.health import HealthMonitor
from app.instances import ApplicationError, InstanceService
from app.logs import LogBuffer
from app.matching import MatchingService
from app.network import PolicyTransport
from app.passkeys import PasskeyService
from app.prowlarr import ProwlarrService
from app.registrations import RegistrationService
from app.search import SearchService
from app.submission_worker import SubmissionWorker
from app.submissions import SubmissionService


def create_app(
    settings: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    *,
    start_submission_worker: bool = True,
    start_health_monitor: bool = True,
) -> FastAPI:
    current_settings = settings or Settings.from_environment()
    database = Database(current_settings.database_path)
    database.initialize()
    cipher = ApiKeyCipher.from_file(current_settings.master_key_path)
    _verify_master_key(database, cipher)
    owned_transport = PolicyTransport(current_settings) if transport is None else None
    active_transport = owned_transport if owned_transport is not None else transport
    auth = AuthService(database, current_settings.initial_admin_password)
    passkeys = PasskeyService(current_settings, database, auth)
    health = HealthMonitor(database, cipher, active_transport)
    service = InstanceService(
        current_settings, database, cipher, active_transport, health
    )
    prowlarr = ProwlarrService(
        current_settings, database, cipher, active_transport, health
    )
    search = SearchService(database, prowlarr)
    matching = MatchingService(database, cipher, search, active_transport)
    registrations = RegistrationService(
        database, cipher, search, matching, active_transport
    )
    submissions = SubmissionService(
        database, cipher, search, matching, prowlarr, active_transport
    )
    log_buffer = LogBuffer(maxlen=500)
    log_buffer.setLevel(logging.INFO)
    app_logger = logging.getLogger("arr_orchestrator")

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        task: asyncio.Task[None] | None = None
        health_task: asyncio.Task[None] | None = None
        try:
            if app_logger.level == logging.NOTSET or app_logger.level > logging.INFO:
                app_logger.setLevel(logging.INFO)
            if log_buffer not in app_logger.handlers:
                app_logger.addHandler(log_buffer)
            application.state.log_buffer = log_buffer
            logging.getLogger("arr_orchestrator.main").info("ARR Orchestrator started.")
            database.recover_submission_jobs()
            worker = SubmissionWorker(database, cipher, active_transport, prowlarr=prowlarr)
            application.state.submission_worker = worker
            task = (
                asyncio.create_task(worker.run_forever())
                if start_submission_worker
                else None
            )
            application.state.submission_worker_task = task
            application.state.health_monitor = health
            health_task = (
                asyncio.create_task(health.run_forever()) if start_health_monitor else None
            )
            application.state.health_monitor_task = health_task
            yield
        finally:
            for running_task in (task, health_task):
                if running_task is None:
                    continue
                running_task.cancel()
                with suppress(asyncio.CancelledError):
                    await running_task
            if owned_transport is not None:
                await owned_transport.shutdown()
            app_logger.removeHandler(log_buffer)

    app = FastAPI(title="ARR Orchestrator", lifespan=lifespan)
    app.state.log_buffer = log_buffer
    app.add_exception_handler(ApplicationError, application_error_handler)
    app.add_exception_handler(RequestValidationError, request_validation_error_handler)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(
        create_router(
            service,
            prowlarr,
            search,
            matching,
            registrations,
            submissions,
            auth,
            database,
            log_buffer=log_buffer,
            passkeys=passkeys,
            secure_cookies=not current_settings.allow_insecure_http,
        )
    )

    static_dir = Path(__file__).resolve().parent.parent / "web" / "dist"
    if static_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=static_dir / "assets"), name="assets")

        @app.get("/", include_in_schema=False)
        def frontend() -> FileResponse:
            return FileResponse(static_dir / "index.html")

    return app


def _verify_master_key(database: Database, cipher: ApiKeyCipher) -> None:
    instances, prowlarr_key, submissions = database.encrypted_records()
    try:
        for instance_id, encrypted in instances:
            cipher.decrypt(instance_id, encrypted)
        if prowlarr_key is not None:
            cipher.decrypt_prowlarr(prowlarr_key)
        for request_id, encrypted in submissions:
            cipher.decrypt_submission(request_id, encrypted)
    except (InvalidTag, KeyError, TypeError, ValueError) as error:
        raise ValueError(
            "The master key cannot decrypt existing stored data."
        ) from error

