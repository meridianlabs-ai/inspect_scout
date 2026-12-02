"""Config REST API endpoints."""

from pathlib import Path as PathlibPath
from typing import NamedTuple

import anyio
from fastapi import APIRouter, Header, HTTPException, Request, Response
from inspect_ai._util.error import PrerequisiteError
from starlette.status import (
    HTTP_400_BAD_REQUEST,
    HTTP_404_NOT_FOUND,
    HTTP_412_PRECONDITION_FAILED,
)
from upath import UPath

from inspect_scout._transcript.eval_log import EvalLogTranscriptsView

from .._project._project import (
    EtagMismatchError,
    read_project,
    read_project_config_with_etag,
    write_project_config,
)
from .._project.types import ProjectConfig
from .._util.constants import DEFAULT_SCANS_DIR
from .._util.trust import lowest_trust_content
from ._api_v2_types import AppConfig, AppDir
from ._server_common import InspectPydanticJSONResponse
from .invalidationTopics import notify_topics
from .types import ViewConfig


class DataDirs(NamedTuple):
    """The transcripts and scans locations a viewer shows."""

    transcripts: str | None
    scans: str


def resolve_data_dirs(view_config: ViewConfig) -> DataDirs:
    """Resolve the viewer's data locations from CLI overrides and the project."""
    project = read_project()
    return DataDirs(
        transcripts=view_config.transcripts_cli or project.transcripts,
        scans=view_config.scans_cli or project.scans or DEFAULT_SCANS_DIR,
    )


def build_app_config(view_config: ViewConfig) -> AppConfig:
    """Build the application configuration served at /app-config."""
    project = read_project()
    dirs = resolve_data_dirs(view_config)
    return AppConfig(
        **project.model_dump(
            exclude={"transcripts", "scans", "results", "trust_content"}
        ),
        home_dir=UPath(PathlibPath.home()).resolve().as_uri(),
        project_dir=UPath(PathlibPath.cwd()).resolve().as_uri(),
        transcripts=AppDir(
            dir=UPath(dirs.transcripts).resolve().as_uri(),
            source="cli" if view_config.transcripts_cli else "project",
        )
        if dirs.transcripts is not None
        else None,
        scans=AppDir(
            dir=UPath(dirs.scans).resolve().as_uri(),
            source="cli" if view_config.scans_cli else "project",
        ),
        trust_content=lowest_trust_content(
            view_config.trust_content_cli, project.trust_content
        ),
    )


def create_config_router(
    view_config: ViewConfig | None = None,
) -> APIRouter:
    """Create config API router.

    Args:
        view_config: View configuration.

    Returns:
        Configured APIRouter with config endpoints.
    """
    router = APIRouter(tags=["config"])
    view_config = view_config or ViewConfig()

    @router.get(
        "/app-config",
        response_model=AppConfig,
        response_class=InspectPydanticJSONResponse,
        summary="Get application configuration",
        description="Returns app config including transcripts and scans directories.",
    )
    def config(request: Request) -> AppConfig:
        """Return application configuration."""
        EvalLogTranscriptsView.clear_cache()
        return build_app_config(view_config)

    @router.get(
        "/project/config",
        response_model=ProjectConfig,
        response_class=InspectPydanticJSONResponse,
        summary="Get project configuration",
        description="Returns the project configuration from scout.yaml. "
        "The ETag header contains a hash of the file for conditional updates.",
    )
    def get_project_config() -> Response:
        """Return project configuration with ETag header."""
        config, etag = read_project_config_with_etag()

        return InspectPydanticJSONResponse(
            content=config,
            headers={"ETag": f'"{etag}"'},
        )

    @router.put(
        "/project/config",
        response_model=ProjectConfig,
        response_class=InspectPydanticJSONResponse,
        summary="Update project configuration",
        description="Updates the project configuration in scout.yaml while preserving "
        "comments and formatting. Optionally include If-Match header with current ETag for "
        "optimistic concurrency control. Omit If-Match to force save.",
    )
    async def put_project_config(
        config: ProjectConfig,
        if_match: str | None = Header(
            default=None,
            description="ETag from GET request (optional, omit to force save)",
        ),
    ) -> Response:
        """Update project configuration with comment preservation.

        The body is a patch: keys it omits are left unchanged in scout.yaml,
        and a key sent as null (or an empty list/dict) is removed. See
        `write_project_config`.
        """
        # Parse the If-Match header (may be quoted), None means force save
        expected_etag = if_match.strip('"') if if_match else None

        try:
            updated_config, new_etag = await anyio.to_thread.run_sync(
                lambda: write_project_config(config, expected_etag)
            )
        except FileNotFoundError:
            raise HTTPException(
                status_code=HTTP_404_NOT_FOUND,
                detail="Project config file (scout.yaml) not found",
            ) from None
        except EtagMismatchError:
            raise HTTPException(
                status_code=HTTP_412_PRECONDITION_FAILED,
                detail="Config file has been modified. Please refresh and try again.",
            ) from None
        except PrerequisiteError as e:
            raise HTTPException(
                status_code=HTTP_400_BAD_REQUEST,
                detail=str(e),
            ) from None

        await notify_topics(["project-config"])

        return InspectPydanticJSONResponse(
            content=updated_config,
            headers={"ETag": f'"{new_etag}"'},
        )

    return router
