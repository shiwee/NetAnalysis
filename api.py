import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from agent_service import AgentService
from service_store import ServiceStore, User


logger = logging.getLogger(__name__)
bearer_scheme = HTTPBearer(auto_error=False)


class LoginRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=1, max_length=1024)


class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=12, max_length=1024)


class CreateSessionRequest(BaseModel):
    title: str = "New conversation"


class CreateTurnRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=20_000)


def create_app(store: ServiceStore | None = None,
               service: AgentService | None = None) -> FastAPI:
    app_store = store or ServiceStore()
    app_service = service or AgentService(app_store)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        logger.info("Agent service started; executable tools are disabled")
        yield
        app_service.close()

    app = FastAPI(title="Local Agent Service", lifespan=lifespan)
    app.state.store = app_store
    app.state.service = app_service
    web_directory = Path(__file__).with_name("web")
    app.mount("/static", StaticFiles(directory=web_directory), name="static")

    @app.get("/", include_in_schema=False)
    def web_home():
        return FileResponse(web_directory / "index.html")

    def authenticated_user(
        credentials: Annotated[
            HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    ) -> User:
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
                headers={"WWW-Authenticate": "Bearer"},
            )
        user = app_store.user_for_token(credentials.credentials)
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return user

    @app.get("/health")
    def health():
        return {"status": "ok", "agent_tools": "disabled"}

    @app.post("/auth/register", status_code=status.HTTP_201_CREATED)
    def register(request: RegisterRequest):
        try:
            user = app_store.create_user(request.username, request.password)
        except ValueError as exc:
            error_status = (
                status.HTTP_409_CONFLICT
                if "already exists" in str(exc)
                else status.HTTP_400_BAD_REQUEST
            )
            raise HTTPException(
                status_code=error_status, detail=str(exc)) from exc
        return {"user": {"id": user.id, "username": user.username}}

    @app.post("/auth/login")
    def login(request: LoginRequest):
        result = app_store.issue_token(request.username, request.password)
        if result is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid username or password",
                headers={"WWW-Authenticate": "Bearer"},
            )
        token, user = result
        return {"access_token": token, "token_type": "bearer",
                "user": {"id": user.id, "username": user.username}}

    @app.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
    def logout(
        credentials: Annotated[
            HTTPAuthorizationCredentials, Depends(bearer_scheme)],
        _: Annotated[User, Depends(authenticated_user)],
    ):
        app_store.revoke_token(credentials.credentials)

    @app.get("/sessions")
    def list_sessions(user: Annotated[User, Depends(authenticated_user)]):
        return {"sessions": app_service.list_sessions(user.id)}

    @app.post("/sessions", status_code=status.HTTP_201_CREATED)
    def create_session(
        request: CreateSessionRequest,
        user: Annotated[User, Depends(authenticated_user)],
    ):
        return app_service.create_session(user.id, request.title)

    @app.get("/sessions/{session_id}")
    def get_session(
        session_id: str,
        user: Annotated[User, Depends(authenticated_user)],
    ):
        session = app_store.load_session(user.id, session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        return {
            "id": session["id"],
            "title": session["title"],
            "messages": session["messages"],
        }

    @app.post("/sessions/{session_id}/turns", status_code=status.HTTP_202_ACCEPTED)
    def submit_turn(
        session_id: str,
        request: CreateTurnRequest,
        user: Annotated[User, Depends(authenticated_user)],
    ):
        try:
            turn_id = app_service.submit_turn(user.id, session_id, request.prompt)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Session not found") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"turn_id": turn_id, "status": "queued"}

    @app.get("/sessions/{session_id}/turns/{turn_id}/events")
    async def stream_turn_events(
        session_id: str,
        turn_id: str,
        user: Annotated[User, Depends(authenticated_user)],
        last_event_id: Annotated[int, Header(alias="Last-Event-ID")] = 0,
    ):
        try:
            app_service.turn_status(user.id, session_id, turn_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Turn not found") from exc

        async def event_stream():
            cursor = max(0, last_event_id)
            while True:
                events = await asyncio.to_thread(
                    app_service.events, user.id, session_id, turn_id, cursor)
                for event in events:
                    cursor = event["id"]
                    payload = {
                        "schema_version": event["schema_version"],
                        **event["data"],
                    }
                    yield (
                        f"id: {event['id']}\n"
                        f"event: {event['type']}\n"
                        f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    )
                try:
                    turn_status = await asyncio.to_thread(
                        app_service.turn_status, user.id, session_id, turn_id)
                except LookupError:
                    return
                if turn_status in ("completed", "failed", "cancelled") and not events:
                    return
                if not events:
                    yield ": keep-alive\n\n"
                    await asyncio.sleep(0.25)

        return StreamingResponse(
            event_stream(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/sessions/{session_id}/turns/{turn_id}")
    def get_turn_status(
        session_id: str,
        turn_id: str,
        user: Annotated[User, Depends(authenticated_user)],
    ):
        try:
            return {"turn_id": turn_id,
                    "status": app_service.turn_status(user.id, session_id, turn_id)}
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Turn not found") from exc

    @app.post("/sessions/{session_id}/turns/{turn_id}/cancel")
    def cancel_turn(
        session_id: str,
        turn_id: str,
        user: Annotated[User, Depends(authenticated_user)],
    ):
        try:
            result = app_service.cancel_turn(user.id, session_id, turn_id)
            return {"turn_id": turn_id, "status": result}
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Turn not found") from exc

    return app


app = create_app()
