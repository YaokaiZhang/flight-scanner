"""Seam 1: scans never pile up. A scan that outlives its half hour gets one successor waiting
behind it, not one per tick."""

import dagster as dg
import pytest
from dagster._core.remote_origin import (
    RegisteredCodeLocationOrigin,
    RemoteJobOrigin,
    RemoteRepositoryOrigin,
)

from flight_scanner.pipeline.definitions import scan_schedule

JOB = dg.JobDefinition(graph_def=dg.GraphDefinition(name="scan"))
# a queued run must say where its code lives
ORIGIN = RemoteJobOrigin(
    RemoteRepositoryOrigin(RegisteredCodeLocationOrigin("test"), "repo"), "scan"
)


def tick(*statuses: dg.DagsterRunStatus) -> list[dg.RunRequest]:
    with dg.instance_for_test() as instance:
        for i, status in enumerate(statuses):
            run = dg.DagsterRun(
                job_name="scan", run_id=f"r{i}", status=status, remote_job_origin=ORIGIN
            )
            instance.add_run(run)
        # Close the context before the instance. Its context.instance is a second instance it
        # enters from the ref; left open, that one exits only when garbage collected, after the
        # outer one, and puts the dead outer instance's defs state storage back as the current.
        with dg.build_schedule_context(instance=instance) as context:
            return scan_schedule(JOB).evaluate_tick(context).run_requests or []


def test_an_idle_slot_gets_a_scan():
    assert len(tick()) == 1


def test_a_running_scan_gets_one_successor_waiting_behind_it():
    assert len(tick(dg.DagsterRunStatus.STARTED)) == 1


@pytest.mark.parametrize(
    "status",
    [dg.DagsterRunStatus.QUEUED, dg.DagsterRunStatus.NOT_STARTED, dg.DagsterRunStatus.STARTING],
)
def test_no_second_scan_queues_while_one_waits(status):
    assert tick(dg.DagsterRunStatus.STARTED, status) == []


def test_finished_scans_do_not_count():
    assert len(tick(dg.DagsterRunStatus.SUCCESS, dg.DagsterRunStatus.CANCELED)) == 1


def test_it_keeps_the_schedule_name_and_runs_by_default():
    schedule = scan_schedule(JOB)
    assert schedule.name == "scan_schedule"
    assert schedule.default_status == dg.DefaultScheduleStatus.RUNNING
