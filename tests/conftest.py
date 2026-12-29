"""Test-wide defaults.

Outside the test suite Tankarr refuses to run without a login and creates one
on first start (see ``tankarr.auth.ensure_login``). Most tests build an app
without credentials on purpose, so they opt out here; the tests of that
behaviour set ``auth_required=True`` explicitly.
"""

from __future__ import annotations

import os

os.environ.setdefault("TANKARR_AUTH_REQUIRED", "false")

import asyncio

import pytest


@pytest.fixture(autouse=True)
def _no_scheduled_nightly_maintenance(monkeypatch):
    """Keep the nightly worker's own schedule out of the suite.

    Every app a test builds starts the maintenance loop, which runs backup,
    recycle, repair and cleanup between 03:00 and 06:00 local time: a suite
    run in that window moved library files under unrelated tests. Tests of
    the worker call ``run_once`` directly; the first-start record is kept.
    """

    from tankarr.maintenance import MaintenanceWorker

    async def first_start_only(self):
        await self._save()
        await asyncio.Event().wait()

    monkeypatch.setattr(MaintenanceWorker, "run", first_start_only)
