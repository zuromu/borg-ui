"""A repository's pre-backup hooks run before its local path is checked (#1761).

A repository can live on a volume that a pre-backup script mounts. The
repository path check in `BackupService.execute_backup` runs before those
hooks, so the script never got the chance to make the repository available.
"""

import json
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.database.models import Repository
from app.services.backup_service import BackupService

from tests.unit.test_backup_post_hooks_on_early_exit import _session
from tests.unit.test_backup_service_mocks import (
    _mock_backup_job,
    _notification_service_mock,
)

PRE_OK = {
    "success": True,
    "execution_logs": ["pre: mounted the volume"],
    "scripts_executed": 1,
    "scripts_failed": 0,
    "using_library": True,
}
POST_OK = {
    "success": True,
    "execution_logs": ["post: unmounted the volume"],
    "scripts_executed": 1,
    "scripts_failed": 0,
    "using_library": True,
}


@pytest.fixture
def service():
    with patch("app.services.backup_service.settings") as conf:
        conf.data_dir = "/tmp/borg-data"
        conf.backup_timeout = 3600
        conf.script_timeout = 60
        conf.borg_info_timeout = 60
        conf.borg_list_timeout = 60
        conf.source_size_timeout = 120
        yield BackupService()


@pytest.mark.asyncio
async def test_a_mounting_pre_backup_hook_runs_before_the_repository_path_check(
    service, tmp_path
):
    repo_path = tmp_path / "usb" / "repo"
    repo = Repository(
        id=1761,
        path=str(repo_path),
        name="usb",
        borg_version=2,
        source_directories=json.dumps([str(tmp_path)]),
        continue_on_hook_failure=False,
    )
    job = _mock_backup_job(id=1761, status="pending", scheduled_job_id=None, logs=None)

    async def execute_hooks(**kwargs):
        if kwargs["hook_type"] == "pre-backup":
            # what a script mounting the volume holding the repository does
            repo_path.mkdir(parents=True)
            return PRE_OK
        return POST_OK

    hooks = AsyncMock(side_effect=execute_hooks)

    borg = AsyncMock()
    borg.returncode = 2
    borg.stdout = AsyncMock()
    borg.stdout.__aiter__.return_value = iter([])

    session = _session(job, repo)
    with ExitStack() as stack:
        stack.enter_context(
            patch("app.services.backup_service.SessionLocal", return_value=session)
        )
        stack.enter_context(
            patch("app.services.backup_service.resolve_backup_job", return_value=job)
        )
        stack.enter_context(
            patch(
                "app.services.backup_service.notification_service",
                _notification_service_mock(),
            )
        )
        stack.enter_context(patch("app.services.backup_service.mqtt_service"))
        stack.enter_context(
            patch.object(
                service, "_calculate_and_update_size_background", new=AsyncMock()
            )
        )
        stack.enter_context(patch.object(service, "_execute_hooks", hooks))
        stack.enter_context(
            patch(
                "app.services.backup_service.acquire_repository_command_lock",
                AsyncMock(return_value=MagicMock()),
            )
        )
        stack.enter_context(patch("app.services.backup_service.refresh_backup_job"))
        borg_run = stack.enter_context(
            patch(
                "app.services.backup_service.asyncio.create_subprocess_exec",
                return_value=borg,
            )
        )
        await service.execute_backup(job.id, repo.path, db=session)

    pre_calls = [
        call
        for call in hooks.await_args_list
        if call.kwargs.get("hook_type") == "pre-backup"
    ]
    assert len(pre_calls) == 1
    assert "repositoryDirNotExist" not in (job.error_message or "")
    borg_run.assert_called()
