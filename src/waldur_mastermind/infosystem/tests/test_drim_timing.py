from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from django.test import SimpleTestCase
from freezegun import freeze_time

from waldur_mastermind.infosystem import enums
from waldur_mastermind.infosystem.drim import timing

START = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)


def event(minute, stage=None, percent=None, **detail):
    payload = {}
    if stage:
        payload["stage"] = stage
    if percent is not None:
        payload["progressPercent"] = percent
    if detail:
        payload["detail"] = detail
    return SimpleNamespace(
        received_at=START + timedelta(minutes=minute),
        payload=payload,
        event=enums.DREvents.PROGRESS,
        source=enums.DREventSources.SERVICE,
    )


def disk(name, start, end, size=10, percents=(None, None)):
    path = f"snapshots/vm/{name}/disk-0"
    return [
        event(
            start,
            "upload",
            percents[0],
            component=name,
            artifact=path,
            step="preparing",
            itemsTotal=3,
        ),
        event(
            end,
            "upload",
            percents[1],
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
    @freeze_time(START + timedelta(minutes=12))
    def test_stages_artifacts_and_an_estimate_from_the_pace(self):
        events = [
            event(0, "snapshot", 2),
            # Upload begins at 20% at minute 2; two disks stored, the third half read.
            *disk("web-1", 2, 8, percents=(20, 40)),
            *disk("db-1", 2, 10, percents=(20, 50)),
            event(
                10,
                "upload",
                60,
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
        self.assertEqual(result["elapsed_seconds"], 12 * 60)
        self.assertEqual(
            [(s["stage"], s["seconds"]) for s in result["stages"]],
            [("snapshot", 120), ("upload", 10 * 60)],
        )
        self.assertEqual(
            [
                (a["artifact"], a["seconds"], a["bytes"], a["step"], a["bytes_done"])
                for a in result["artifacts"]
            ],
            [
                ("snapshots/vm/web-1/disk-0", 360, 10, "stored", 10),
                ("snapshots/vm/db-1/disk-0", 480, 10, "stored", 10),
                ("snapshots/vm/app-1/disk-0", 120, None, "reading", 5),
            ],
        )
        # 40 of the upload's 80 points in 10 minutes: 10 more to go,
        # whether the disks were read in parallel or not.
        self.assertEqual(result["eta_seconds"], 600)
        self.assertEqual(result["estimated_end"], START + timedelta(minutes=22))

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
