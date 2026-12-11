# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for the training session cap function, with fakes for every AWS call. Run: python -m pytest -q ."""
import json
import os
import sys
import types

import pytest

os.environ.update(AWS_REGION="us-west-2", AWS_DEFAULT_REGION="us-west-2", USAGE_PREFIX="USW2-", AUDIT_TABLE="audit",
                  TRACK_TABLE="track", NOTIFY_TOPIC_ARN="arn:sns", AWS_ACCESS_KEY_ID="x", AWS_SECRET_ACCESS_KEY="x")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import index as L  # noqa: E402

MODEL = "arn:aws:sagemaker:us-west-2:aws:hub-content/SageMakerPublicHub/Model/m/1.0.0"


class FakeDDB:
    def __init__(self):
        self.items = []
        self.exceptions = types.SimpleNamespace(ConditionalCheckFailedException=KeyError)

    def put_item(self, TableName, Item, **kw):
        if kw.get("ConditionExpression") and any(i["Item"] == Item for i in self.items):
            raise KeyError
        self.items.append({"Table": TableName, "Item": Item})


class FakeSNS:
    def __init__(self):
        self.sent = []

    def publish(self, **kw):
        self.sent.append(kw)


class FakePricing:
    def __init__(self, prices):
        self.prices = prices

    def get_products(self, ServiceCode, Filters, MaxResults):
        usage = [f["Value"] for f in Filters if f["Field"] == "usagetype"][0]
        if usage not in self.prices:
            return {"PriceList": []}
        doc = {"terms": {"OnDemand": {"t": {"priceDimensions": {"d": {"pricePerUnit": {"USD": str(self.prices[usage])}}}}}}}
        return {"PriceList": [json.dumps(doc)]}


def sessions(tags, tokens=(1_000_000, 1_000_000, 1_000_000)):
    def sm(op, body):
        if op == "ListTrainingSessions":
            return {"TrainingSessionSummaries": [
                {"TrainingSessionStatus": "Running", "TrainingSessionArn": "arn:aws:sagemaker:us-west-2:1:training-session/s1"}]}
        if op == "ListTags":
            return {"Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}
        if op == "DescribeTrainingSession":
            return {"TrainingSessionDetail": {"TrainingSessionStatus": "Running", "ModelConfig": {"BaseModelArn": MODEL},
                                              "BillableTokenUsage": dict(zip(("PrefillTokenCount", "SampleTokenCount",
                                                                              "TrainingTokenCount"), tokens))}}
        if op == "StopTrainingSession":
            calls.append(body["TrainingSessionName"])
            return {}
        if op == "ListJobs":
            return {"JobSummaries": []}
        raise AssertionError(op)
    calls = []
    return sm, calls


@pytest.fixture
def aws(monkeypatch):
    ddb, sns = FakeDDB(), FakeSNS()
    monkeypatch.setattr(L, "ddb", ddb)
    monkeypatch.setattr(L, "sns", sns)
    L.CACHE.clear()
    return ddb, sns


CTX = types.SimpleNamespace(aws_request_id="r1")
PRICED = {f"USW2-MultiTurnRFT:Session-LORA-{d}-m": 1.0 for d in L.DIMS}


def test_a_session_over_its_dollar_cap_is_stopped_and_reported(aws, monkeypatch, capsys):
    ddb, sns = aws
    sm, stopped = sessions({"BudgetControlAction": "Stop", "BudgetControlMaxUsd": "2"})
    monkeypatch.setattr(L, "sm", sm)
    monkeypatch.setattr(L, "pr", FakePricing(PRICED))
    assert L.lambda_handler({}, CTX) == {"mode": "cap", "stopped": 1}
    assert stopped == ["s1"] and sns.sent[0]["Subject"] == "Budget Control (cap): stopped"


def test_a_dollar_cap_without_a_list_price_is_logged_and_reported_once(aws, monkeypatch, capsys):
    ddb, sns = aws
    sm, stopped = sessions({"BudgetControlAction": "Stop", "BudgetControlMaxUsd": "2"})
    monkeypatch.setattr(L, "sm", sm)
    monkeypatch.setattr(L, "pr", FakePricing({}))
    L.lambda_handler({}, CTX)
    L.lambda_handler({}, CTX)
    assert stopped == []
    warning = ("s1: we couldn't get the list price for m (no list price for this model in us-west-2 yet), so the dollar"
               " cap wasn't checked this time. The token cap still applies.")
    assert warning in capsys.readouterr().out
    assert len(sns.sent) == 1 and sns.sent[0]["Subject"] == "Budget Control (cap): notice"
    assert sns.sent[0]["Message"] == warning


class FailingPricing:
    def __init__(self):
        self.calls = 0

    def get_products(self, ServiceCode, Filters, MaxResults):
        self.calls += 1
        raise RuntimeError("An error occurred (AccessDeniedException) when calling the GetProducts operation")


def test_a_failed_price_lookup_is_reported_with_its_reason_and_retried(aws, monkeypatch, capsys):
    ddb, sns = aws
    sm, stopped = sessions({"BudgetControlAction": "Stop", "BudgetControlMaxUsd": "2"})
    monkeypatch.setattr(L, "sm", sm)
    pricing = FailingPricing()
    monkeypatch.setattr(L, "pr", pricing)
    L.lambda_handler({}, CTX)
    L.lambda_handler({}, CTX)
    assert stopped == [] and pricing.calls == 2
    warning = ("s1: we couldn't get the list price for m (An error occurred (AccessDeniedException) when calling the"
               " GetProducts operation), so the dollar cap wasn't checked this time. The token cap still applies.")
    assert capsys.readouterr().out.count(warning) == 2
    assert len(sns.sent) == 1 and sns.sent[0]["Message"] == warning


JOB_ARN = "arn:aws:sagemaker:us-west-2:1:job/AgentRFT/j1"
JOB_PRICED = {f"USW2-MultiTurnRFT:Finetuning-LORA-{d}-m": 1.0 for d in L.DIMS}


def jobs(tags, tokens=(1_000_000, 1_000_000, 1_000_000), pages=1):
    def sm(op, body):
        if op == "ListTrainingSessions":
            return {"TrainingSessionSummaries": []}
        if op == "ListJobs":
            assert body["JobCategory"] == "AgentRFT" and body["StatusEquals"] == "InProgress"
            listed.append(body.get("NextToken"))
            page = {"JobSummaries": [{"JobName": "j1", "JobArn": JOB_ARN, "JobStatus": "InProgress"}]}
            if len(listed) < pages:
                page["NextToken"] = f"t{len(listed)}"
            return page
        if op == "ListTags":
            assert body["ResourceArn"] == JOB_ARN
            return {"Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}
        if op == "DescribeJob":
            doc = {"TrainingConfig": {"BaseModelArn": MODEL},
                   "ServiceOutput": {"BillableTokenUsage": dict(zip(("PrefillTokenCount", "SampleTokenCount",
                                                                     "TrainTokenCount"), tokens)),
                                     "ProgressInfo": {"CurrentStep": 3, "MaxSteps": 10}}}
            return {"JobStatus": "InProgress", "JobArn": JOB_ARN, "JobConfigDocument": json.dumps(doc)}
        if op == "StopJob":
            assert body["JobCategory"] == "AgentRFT"
            calls.append(body["JobName"])
            return {}
        raise AssertionError(op)
    calls, listed = [], []
    return sm, calls


def test_a_job_over_its_dollar_cap_is_stopped_at_the_job_price(aws, monkeypatch):
    ddb, sns = aws
    sm, stopped = jobs({"BudgetControlAction": "Stop", "BudgetControlMaxUsd": "2"})
    monkeypatch.setattr(L, "sm", sm)
    monkeypatch.setattr(L, "pr", FakePricing(JOB_PRICED))
    assert L.lambda_handler({}, CTX) == {"mode": "cap", "stopped": 1}
    assert stopped == ["j1"] and "j1:" in sns.sent[0]["Message"]
    row = ddb.items[0]["Item"]
    assert row["ResourceType"] == {"S": "AWS::SageMaker::Job"} and row["ResourceId"] == {"S": JOB_ARN}


def test_a_job_under_its_cap_or_without_cap_tags_is_left_running(aws, monkeypatch):
    for tags in ({"BudgetControlAction": "Stop", "BudgetControlMaxUsd": "10"}, {"BudgetControlAction": "Stop"}):
        sm, stopped = jobs(tags)
        monkeypatch.setattr(L, "sm", sm)
        monkeypatch.setattr(L, "pr", FakePricing(JOB_PRICED))
        assert L.lambda_handler({}, CTX)["stopped"] == 0 and stopped == []


def test_a_job_with_inform_is_recorded_not_stopped(aws, monkeypatch):
    ddb, sns = aws
    sm, stopped = jobs({"BudgetControlMaxBilledTokens": "100"})
    monkeypatch.setattr(L, "sm", sm)
    monkeypatch.setattr(L, "pr", FakePricing(JOB_PRICED))
    L.lambda_handler({}, CTX)
    assert stopped == [] and "Inform only" in ddb.items[-1]["Item"]["ActionDetails"]["S"]


def test_budget_mode_stops_every_tagged_job_and_lists_every_page(aws, monkeypatch):
    sm, stopped = jobs({"BudgetControlAction": "Terminate"}, pages=2)
    monkeypatch.setattr(L, "sm", sm)
    monkeypatch.setattr(L, "pr", FakePricing(JOB_PRICED))
    assert L.lambda_handler({"mode": "budget", "executionId": "e1"}, CTX)["stopped"] == 2
    assert stopped == ["j1", "j1"]


def test_a_region_without_a_price_list_prefix_skips_pricing_and_keeps_the_token_cap(aws, monkeypatch, capsys):
    ddb, sns = aws
    sm, stopped = sessions({"BudgetControlAction": "Stop", "BudgetControlMaxUsd": "2", "BudgetControlMaxBilledTokens": "100"})
    monkeypatch.setattr(L, "sm", sm)
    pricing = FailingPricing()
    monkeypatch.setattr(L, "pr", pricing)
    monkeypatch.setattr(L, "USAGE_PREFIX", "")
    L.lambda_handler({}, CTX)
    assert pricing.calls == 0 and stopped == ["s1"]
    assert "(dollar caps aren't supported in us-west-2 yet)" in sns.sent[0]["Message"]


def test_the_token_cap_still_stops_a_session_with_no_list_price(aws, monkeypatch):
    ddb, sns = aws
    sm, stopped = sessions({"BudgetControlAction": "Stop", "BudgetControlMaxUsd": "2", "BudgetControlMaxBilledTokens": "100"})
    monkeypatch.setattr(L, "sm", sm)
    monkeypatch.setattr(L, "pr", FakePricing({}))
    L.lambda_handler({}, CTX)
    assert stopped == ["s1"] and sns.sent[0]["Subject"] == "Budget Control (cap): stopped"
    assert "so the dollar cap wasn't checked this time. The token cap still applies." in sns.sent[0]["Message"]
