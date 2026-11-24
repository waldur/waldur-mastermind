from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from django.test import SimpleTestCase
from freezegun import freeze_time

from waldur_mastermind.infosystem import enums
from waldur_mastermind.infosystem.drim import timing

START = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)


def event(minute, stage=None, **detail):
    payload = {}
    if stage:
        payload["stage"] = stage
    if detail:
        payload["detail"] = detail
    return SimpleNamespace(
        received_at=START + timedelta(minutes=minute), payload=payload
    )


def disk(name, start, end, size=10):
    path = f"snapshots/vm/{name}/disk-0"
    return [
        event(
            start,
            "upload",
            component=name,
            artifact=path,
            step="preparing",
            itemsTotal=3,
        ),
        event(
            end,
            "upload",
            component=name,
            artifact=path,
            step="stored",
            bytesDone=size,
            bytesTotal=size,
            itemsTotal=3,
        ),
    ]


def operation(state=enums.DRStates.RUNNING, finished=None):
    return SimpleNamespace(state=state, finished_at=finished, claimed_at=START)


class TimingTest(SimpleTestCase):
    @freeze_time(START + timedelta(minutes=16))
    def test_stages_artifacts_and_an_estimate_from_the_disks_done(self):
        events = [
            event(0, "snapshot"),
            *disk("web-1", 2, 8),  # 6 min
            *disk("db-1", 8, 14),  # 6 min
            # The third disk, half read.
            event(
                14,
                "upload",
                component="app-1",
                artifact="snapshots/vm/app-1/disk-0",
                step="reading",
                bytesDone=5,
                bytesTotal=10,
                itemsDone=2,
                itemsTotal=3,
            ),
        ]
        result = timing.timing(operation(), events)
        self.assertEqual(result["elapsed_seconds"], 16 * 60)
        self.assertEqual(
            [(s["stage"], s["seconds"]) for s in result["stages"]],
            [("snapshot", 120), ("upload", 14 * 60)],
        )
        self.assertEqual(
            [(a["artifact"], a["seconds"], a["bytes"]) for a in result["artifacts"]],
            [
                ("snapshots/vm/web-1/disk-0", 360, 10),
                ("snapshots/vm/db-1/disk-0", 360, 10),
                ("snapshots/vm/app-1/disk-0", 120, None),
            ],
        )
        # Six minutes a disk, half of the last one left.
        self.assertEqual(result["eta_seconds"], 180)
        self.assertEqual(result["estimated_end"], START + timedelta(minutes=19))

    @freeze_time(START + timedelta(minutes=3))
    def test_no_estimate_before_a_disk_is_done(self):
        result = timing.timing(
            operation(), [event(0, "snapshot"), *disk("web-1", 2, 99)[:1]]
        )
        self.assertIsNone(result["eta_seconds"])

    def test_a_finished_operation_has_closed_stages_and_no_estimate(self):
        end = START + timedelta(minutes=10)
        result = timing.timing(
            operation(enums.DRStates.COMPLETED, finished=end),
            [event(0, "snapshot"), *disk("web-1", 2, 9)],
        )
        self.assertEqual(result["stages"][-1]["finished_at"], end)
        self.assertEqual(result["elapsed_seconds"], 600)
        self.assertIsNone(result["eta_seconds"])
