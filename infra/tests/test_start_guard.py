"""Offline tests for the start-guard Lambda embedded in infra/start-guard.yaml.

Run:  backend/venv/bin/python -m pytest infra/tests -q
"""
import os
import re
import types

import pytest
from botocore.exceptions import ClientError

TEMPLATE = os.path.join(os.path.dirname(__file__), "..", "start-guard.yaml")


def _inline_code():
    text = open(TEMPLATE, encoding="utf-8").read()
    m = re.search(r"ZipFile: \|\n((?:          .*\n|\n)+)", text)
    return "\n".join(line[10:] for line in m.group(1).splitlines()) + "\n"


CODE = _inline_code()


def test_inline_code_fits_zipfile_limit():
    assert len(CODE.encode()) < 4096, len(CODE.encode())


class FakeAWS:
    """Simulates one instance; `capacity` says which types can start."""

    def __init__(self, state="stopped", itype="t4g.medium", calendar="OPEN", capacity=(), late_fail=()):
        self.state, self.itype, self.calendar = state, itype, calendar
        self.capacity, self.late_fail = set(capacity), set(late_fail)
        self.starts, self.types_set, self.alerts = [], [], []

    # ec2
    def describe_instances(self, InstanceIds):
        return {"Reservations": [{"Instances": [{"State": {"Name": self.state}, "InstanceType": self.itype}]}]}

    def modify_instance_attribute(self, InstanceId, InstanceType):
        assert self.state == "stopped"
        self.itype = InstanceType["Value"]
        self.types_set.append(self.itype)

    def start_instances(self, InstanceIds):
        self.starts.append(self.itype)
        if self.itype in self.late_fail:  # accepted, then fails during 'pending'
            self.state = "stopped"
            return {}
        if self.itype not in self.capacity:
            raise ClientError({"Error": {"Code": "InsufficientInstanceCapacity", "Message": "x"}}, "StartInstances")
        self.state = "running"
        return {}

    # ssm
    def get_calendar_state(self, CalendarNames):
        return {"State": self.calendar}

    # sns
    def publish(self, TopicArn, Subject, Message):
        self.alerts.append((Subject, Message))


@pytest.fixture
def guard(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("INSTANCE_ID", "i-123")
    monkeypatch.setenv("PRIMARY_TYPE", "t4g.medium")
    monkeypatch.setenv("FALLBACK_TYPES", "m7g.medium,t4g.large,m6g.large,m7g.large")
    monkeypatch.setenv("CALENDAR_NAME", "cal")
    monkeypatch.setenv("TOPIC_ARN", "arn:aws:sns:ap-south-1:1:t")
    mod = types.ModuleType("start_guard")
    exec(compile(CODE, "index.py", "exec"), mod.__dict__)
    mod.time = types.SimpleNamespace(time=__import__("time").time, sleep=lambda s: None)

    def make(**kw):
        fake = FakeAWS(**kw)
        mod.ec2 = mod.ssm = mod.sns = fake
        return mod, fake
    return make


def test_already_running_does_nothing(guard):
    mod, aws = guard(state="running")
    assert mod.handler({"final": False}, None) == "ok: running"
    assert aws.starts == [] and aws.alerts == []


def test_calendar_closed_respects_manual_stop(guard):
    mod, aws = guard(calendar="CLOSED", capacity={"t4g.medium"})
    assert mod.handler({"final": False}, None).startswith("skip")
    assert aws.starts == []


def test_retry_primary_succeeds_without_type_change(guard):
    mod, aws = guard(capacity={"t4g.medium"})
    assert mod.handler({"final": False}, None) == "started as t4g.medium"
    assert aws.types_set == [] and aws.itype == "t4g.medium"
    assert aws.alerts[0][0] == "Server started late"


def test_falls_back_in_order_to_first_type_with_capacity(guard):
    mod, aws = guard(capacity={"t4g.large"})
    assert mod.handler({"final": False}, None) == "started as t4g.large"
    assert aws.starts == ["t4g.medium"] * 3 + ["m7g.medium", "t4g.large"]
    assert "runs as t4g.large today" in aws.alerts[0][1]


def test_capacity_failure_after_pending_counts_as_no_capacity(guard):
    mod, aws = guard(capacity={"m7g.medium"}, late_fail={"t4g.medium"})
    assert mod.handler({"final": False}, None) == "started as m7g.medium"


def test_no_capacity_anywhere_resets_type_and_alerts_only_on_final(guard):
    mod, aws = guard()
    assert mod.handler({"final": False}, None) == "failed"
    assert aws.itype == "t4g.medium" and aws.alerts == []
    mod, aws = guard()
    mod.handler({"final": True}, None)
    assert aws.alerts and aws.alerts[0][0] == "Server is DOWN"


def test_other_errors_are_raised_for_the_alarm(guard):
    mod, aws = guard()
    def denied(InstanceIds):
        raise ClientError({"Error": {"Code": "UnauthorizedOperation", "Message": "x"}}, "StartInstances")
    aws.start_instances = denied
    with pytest.raises(ClientError):
        mod.handler({"final": False}, None)


STOP_EVENT = {"source": "aws.ec2", "detail": {"state": "stopped"}}


def test_nightly_stop_reverts_fallback_type(guard):
    mod, aws = guard(itype="m7g.medium", calendar="CLOSED")
    mod.handler(STOP_EVENT, None)
    assert aws.itype == "t4g.medium" and aws.alerts[0][0] == "Server type reverted"


def test_daytime_stop_does_not_revert(guard):
    mod, aws = guard(itype="m7g.medium", calendar="OPEN")
    mod.handler(STOP_EVENT, None)
    assert aws.itype == "m7g.medium" and aws.alerts == []


def test_stop_event_on_primary_type_is_noop(guard):
    mod, aws = guard(calendar="CLOSED")
    mod.handler(STOP_EVENT, None)
    assert aws.types_set == [] and aws.alerts == []
