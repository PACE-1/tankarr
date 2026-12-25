"""Settings -> Library folders: list, add, change and remove them."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from tankarr.library_roots import LibraryRootError
from tankarr.service import RecoveryBlocked


class AddLibraryRootRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=4096)
    label: str = Field(default="", max_length=120)
    categories: list[str] = Field(default_factory=list, max_length=20)
    reader_library: str = Field(default="", max_length=300)


class UpdateLibraryRootRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, max_length=120)
    categories: list[str] | None = Field(default=None, max_length=20)
    reader_library: str | None = Field(default=None, max_length=300)


def register_library_root_routes(app: FastAPI, service: Any) -> None:
    async def change(action: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            # The folders must not change under an import or a deletion.
            async with service._mutation_lock:
                service.assert_mutations_allowed(db_only=True)
                return await asyncio.to_thread(action)
        except KeyError as exc:
            raise HTTPException(404, "Library folder not found") from exc
        except LibraryRootError as exc:
            raise HTTPException(409, str(exc)) from exc
        except RecoveryBlocked as exc:
            raise HTTPException(503, str(exc)) from exc

    @app.get("/api/library/roots")
    async def list_library_roots():
        return {"roots": await asyncio.to_thread(service.roots.listing)}

    @app.post("/api/library/roots", status_code=201)
    async def add_library_root(request: AddLibraryRootRequest):
        return await change(lambda: service.roots.add(**request.model_dump()))

    @app.put("/api/library/roots/{root_id}")
    async def update_library_root(root_id: str, request: UpdateLibraryRootRequest):
        return await change(
            lambda: service.roots.update(
                root_id, **request.model_dump(exclude_unset=True)
            )
        )

    @app.delete("/api/library/roots/{root_id}")
    async def remove_library_root(root_id: str):
        return await change(lambda: service.roots.remove(root_id))
