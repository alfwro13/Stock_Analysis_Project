"""Tests for ops.dependency_update: which lock changes hold a pull back, and the stored plan."""
from datetime import datetime, timedelta, timezone

import pytest

from ops import dependency_update
from scheduling.scheduler_engine import scheduler

pytestmark = pytest.mark.restore_tables("scheduled_dependency_update")

OLD = "numpy==2.1.0 \\\n    --hash=sha256:aa\nscikit-learn==1.9.0 \\\n    --hash=sha256:bb\nxgboost==3.0.0 \\\n    --hash=sha256:cc\n"


@pytest.fixture(autouse=True)
def _no_armed_job():
    yield
    # The test scheduler is stopped, so a replaced job stays queued twice until each copy is removed.
    while scheduler.get_job(dependency_update.JOB_ID) is not None:
        scheduler.remove_job(dependency_update.JOB_ID)


class TestModelPackageChanges:
    def test_scikit_learn_change(self):
        new = OLD.replace("scikit-learn==1.9.0", "scikit-learn==1.9.1")
        assert dependency_update.model_package_changes(OLD, new) == {"scikit-learn": {"from_version": "1.9.0", "to_version": "1.9.1"}}

    def test_xgboost_change(self):
        new = OLD.replace("xgboost==3.0.0", "xgboost==3.1.0")
        assert dependency_update.model_package_changes(OLD, new) == {"xgboost": {"from_version": "3.0.0", "to_version": "3.1.0"}}

    def test_unchanged_model_packages_and_other_package_change(self):
        assert dependency_update.model_package_changes(OLD, OLD) == {}
        assert dependency_update.model_package_changes(OLD, OLD.replace("numpy==2.1.0", "numpy==2.2.0")) == {}

    def test_removed_package(self):
        new = "numpy==2.1.0\nscikit-learn==1.9.0\n"
        assert dependency_update.model_package_changes(OLD, new) == {"xgboost": {"from_version": "3.0.0", "to_version": "removed"}}


class TestPlan:
    CHANGES = {"scikit-learn": {"from_version": "1.9.0", "to_version": "1.9.1"}}

    def test_schedule_pending_clear_round_trip(self):
        assert dependency_update.pending() is None
        at = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=5)
        assert dependency_update.schedule(self.CHANGES, at) == at
        assert dependency_update.pending() == {"scheduled_for": at, "changes": self.CHANGES}
        assert scheduler.get_job(dependency_update.JOB_ID) is not None
        dependency_update.clear()
        assert dependency_update.pending() is None
        assert scheduler.get_job(dependency_update.JOB_ID) is None

    def test_schedule_without_time_uses_plan_start(self, monkeypatch):
        at = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=3)
        monkeypatch.setattr(dependency_update, "plan_start", lambda: at)
        assert dependency_update.schedule(self.CHANGES) == at
        assert dependency_update.pending()["scheduled_for"] == at

    def test_second_plan_replaces_the_first(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        dependency_update.schedule(self.CHANGES, now + timedelta(hours=1))
        dependency_update.schedule({}, now + timedelta(hours=2))
        assert dependency_update.pending() == {"scheduled_for": now + timedelta(hours=2), "changes": {}}

    def test_restore_keeps_a_future_time(self, monkeypatch):
        at = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=6)
        dependency_update.schedule(self.CHANGES, at)
        monkeypatch.setattr(dependency_update, "plan_start", lambda: pytest.fail("a future plan must not be replanned"))
        dependency_update.restore_on_startup()
        assert dependency_update.pending()["scheduled_for"] == at
        assert scheduler.get_job(dependency_update.JOB_ID) is not None

    def test_restore_replans_a_past_time(self, monkeypatch):
        past = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=2)
        dependency_update.schedule(self.CHANGES, past)
        fresh = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=4)
        monkeypatch.setattr(dependency_update, "plan_start", lambda: fresh)
        dependency_update.restore_on_startup()
        assert dependency_update.pending() == {"scheduled_for": fresh, "changes": self.CHANGES}

    def test_restore_without_a_plan_does_nothing(self):
        dependency_update.restore_on_startup()
        assert dependency_update.pending() is None
        assert scheduler.get_job(dependency_update.JOB_ID) is None
