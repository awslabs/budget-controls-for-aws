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
"""Stop SageMaker training sessions and AgentRFT jobs whose spend passes the cap on their tags.

Runs every minute (cap mode) and from the budget state machine (budget mode). In cap mode a session or job is
over when its billed tokens, or their cost at public list price, reach BudgetControlMaxBilledTokens or
BudgetControlMaxUsd. In budget mode every tagged session or job is over. BudgetControlAction decides what happens
then: Stop (or Terminate) stops it, Inform writes one audit row.
"""

import json
import os
import time
import urllib.request
import uuid
from datetime import datetime, timezone

import boto3
import botocore.session
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

REGION = os.environ["AWS_REGION"]
USAGE_PREFIX = os.environ["USAGE_PREFIX"]
AUDIT_TABLE = os.environ["AUDIT_TABLE"]
TRACK_TABLE = os.environ["TRACK_TABLE"]
NOTIFY_TOPIC_ARN = os.environ["NOTIFY_TOPIC_ARN"]
CREDENTIALS = botocore.session.get_session().get_credentials()

ddb = boto3.client("dynamodb")
sns = boto3.client("sns")
pr = boto3.client("pricing", region_name="us-east-1")

ACTIVE_SESSION_STATUSES = {"Running", "Created", "Scheduled", "Blocked"}
DIMS = ("Prefill", "Sample", "Train")
PRICE_TTL_SECONDS = 3600
CACHE = {}  # (sku, model) -> (expires_at, (prices, reason_unusable))

SESSION_SKU = "Session-LORA"
JOB_SKU = "Finetuning-LORA"
JOB_CATEGORY = "AgentRFT"
SESSION_TYPE = "AWS::SageMaker::TrainingSession"
JOB_TYPE = "AWS::SageMaker::Job"
STOP_ACTIONS = ("Stop", "Terminate")


def ddb_string(value):
    return {"S": str(value)}


def now():
    return datetime.now(timezone.utc).isoformat()


def sm(operation, body):
    """Call a SageMaker API with a signed HTTP request; the Lambda runtime's boto3 may not have these APIs yet."""
    request = AWSRequest(
        method="POST",
        url=f"https://api.sagemaker.{REGION}.amazonaws.com/",
        data=json.dumps(body).encode(),
        headers={"X-Amz-Target": f"SageMaker.{operation}", "Content-Type": "application/x-amz-json-1.1"},
    )
    SigV4Auth(CREDENTIALS, "sagemaker", REGION).add_auth(request)
    if not request.url.startswith("https://"):
        raise ValueError("SageMaker endpoint must use https")
    http_request = urllib.request.Request(request.url, data=request.body, headers=dict(request.headers))
    with urllib.request.urlopen(http_request) as response:  # nosec B310 # nosemgrep: dynamic-urllib-use-detected
        return json.loads(response.read() or b"{}")


def paged(operation, body, key):
    """Yield every item of a paginated SageMaker list call."""
    while True:
        page = sm(operation, body)
        yield from page.get(key, [])
        if not page.get("NextToken"):
            return
        body = {**body, "NextToken": page["NextToken"]}


def price(model, sku):
    """Return (USD per 1M tokens per dimension, reason the price is unusable or None), cached for an hour."""
    if not USAGE_PREFIX:
        return {}, f"dollar caps aren't supported in {REGION} yet"
    cached = CACHE.get((sku, model))
    if cached and cached[0] > time.time():
        return cached[1]
    prices = {}
    try:
        for dim in DIMS:
            usage_type = f"{USAGE_PREFIX}MultiTurnRFT:{sku}-{dim}-{model}"
            filters = [
                {"Type": "TERM_MATCH", "Field": "regionCode", "Value": REGION},
                {"Type": "TERM_MATCH", "Field": "usagetype", "Value": usage_type},
            ]
            products = pr.get_products(ServiceCode="AmazonSageMaker", Filters=filters, MaxResults=1)
            for product in products.get("PriceList", []):
                for term in json.loads(product)["terms"].get("OnDemand", {}).values():
                    for price_dimension in term["priceDimensions"].values():
                        prices[dim] = float(price_dimension["pricePerUnit"]["USD"])
    except Exception as e:  # not cached, so the next run retries
        return {}, str(e)
    reason = None if len(prices) == len(DIMS) else f"no list price for this model in {REGION} yet"
    result = (prices, reason)
    CACHE[(sku, model)] = (time.time() + PRICE_TTL_SECONDS, result)
    return result


def audit(execution_id, arn, status, details, tag, resource_type):
    row = {
        "ExecutionID": execution_id,
        "ActionTimestamp": f"{now()}-{uuid.uuid4()}",
        "ResourceId": arn,
        "ResourceType": resource_type,
        "ActionStatus": status,
        "ActionDetails": details,
        "AuditTimestamp": now(),
        "TagApplied": tag,
    }
    ddb.put_item(TableName=AUDIT_TABLE, Item={key: ddb_string(value) for key, value in row.items()})


def first_time(arn, mode):
    """True the first time this resource is seen in this mode; later calls return False."""
    try:
        ddb.put_item(
            TableName=TRACK_TABLE,
            Item={"ResourceId": ddb_string(f"{arn}#{mode}"), "ActionStatus": ddb_string("informed")},
            ConditionExpression="attribute_not_exists(ResourceId)",
        )
        return True
    except ddb.exceptions.ConditionalCheckFailedException:
        return False


def tags_of(arn):
    return {tag["Key"]: tag["Value"] for tag in sm("ListTags", {"ResourceArn": arn}).get("Tags", [])}


def priced(usage, train_key, base_model_arn, sku):
    """Return (model, tokens per dimension, total tokens, USD at list price or None, reason the price is unusable)."""
    model = base_model_arn.split("/Model/")[1].split("/")[0]
    counts = (usage.get("PrefillTokenCount", 0), usage.get("SampleTokenCount", 0), usage.get(train_key, 0))
    tokens = dict(zip(DIMS, counts))
    prices, reason = price(model, sku)
    usd = None if reason else sum(tokens[dim] / 1e6 * prices[dim] for dim in DIMS)
    return model, tokens, sum(tokens.values()), usd, reason


def session_usage(name):
    detail = sm("DescribeTrainingSession", {"TrainingSessionName": name})["TrainingSessionDetail"]
    usage = detail.get("BillableTokenUsage", {})
    base_model_arn = detail["ModelConfig"]["BaseModelArn"]
    return (detail["TrainingSessionStatus"],) + priced(usage, "TrainingTokenCount", base_model_arn, SESSION_SKU)


def job_usage(name):
    """A job's usage and progress live in its JobConfigDocument.ServiceOutput."""
    job = sm("DescribeJob", {"JobName": name, "JobCategory": JOB_CATEGORY})
    document = json.loads(job.get("JobConfigDocument") or "{}")
    service_output = document.get("ServiceOutput", {})
    progress = service_output.get("ProgressInfo") or {}
    status = f"{job['JobStatus']} step={progress.get('CurrentStep')}/{progress.get('MaxSteps')}"
    usage = service_output.get("BillableTokenUsage", {})
    base_model_arn = document["TrainingConfig"]["BaseModelArn"]
    return (status,) + priced(usage, "TrainTokenCount", base_model_arn, JOB_SKU)


def stop(execution_id, arn, name, reason, tag, stopped, stop_operation, stop_body, resource_type):
    try:
        sm(stop_operation, stop_body)
        audit(execution_id, arn, "completed", f"Stop - {reason}; stop requested {now()}", tag, resource_type)
        stopped.append(f"{name}: {reason}")
    except Exception as e:
        audit(execution_id, arn, "failed", f"Stop - {reason}; stop failed: {e}", tag, resource_type)


def check(mode, execution_id, stopped, notices, kind, arn, name, describe, stop_operation, stop_body, resource_type):
    """Compare one session or job with the caps on its tags and act on BudgetControlAction."""
    tags = tags_of(arn)
    action = tags.get("BudgetControlAction", "Inform")
    max_usd = tags.get("BudgetControlMaxUsd")
    max_tokens = tags.get("BudgetControlMaxBilledTokens")
    if mode == "cap" and not max_usd and not max_tokens:
        return
    status, model, tokens, total, usd, reason = describe(name)
    if max_usd and usd is None:  # no usable list price: say once per resource that the dollar cap wasn't checked
        note = (
            f"{name}: we couldn't get the list price for {model} ({reason}), so the dollar cap wasn't checked "
            "this time. The token cap still applies."
        )
        print(json.dumps({kind: name, "warning": note}))
        if first_time(arn, "noprice"):
            notices.append(note)
    over_usd = bool(max_usd) and usd is not None and usd >= float(max_usd)
    over_tokens = bool(max_tokens) and total >= int(max_tokens)
    over = mode == "budget" or over_usd or over_tokens
    usd_text = usd and round(usd, 4)
    snapshot = (
        f"{mode}; {model} tokens={tokens} total={total} usd={usd_text} caps(usd={max_usd},tok={max_tokens}) {status}"
    )
    print(json.dumps({kind: name, "over": over, "action": action, "snap": snapshot}))
    if not over:
        return
    if action in STOP_ACTIONS:
        stop(execution_id, arn, name, snapshot, action, stopped, stop_operation, stop_body, resource_type)
    elif first_time(arn, mode):
        audit(execution_id, arn, "completed", f"Inform - {snapshot}; Inform only", action, resource_type)


def lambda_handler(event, context):
    mode = (event or {}).get("mode", "cap")
    execution_id = event.get("executionId") if mode == "budget" else f"cap-{context.aws_request_id}"
    stopped = []
    notices = []
    for summary in paged("ListTrainingSessions", {"MaxResults": 100}, "TrainingSessionSummaries"):
        if summary["TrainingSessionStatus"] not in ACTIVE_SESSION_STATUSES:
            continue
        arn = summary["TrainingSessionArn"]
        name = arn.rsplit("/", 1)[1]
        stop_body = {"TrainingSessionName": name}
        check(mode, execution_id, stopped, notices, "session", arn, name, session_usage,
              "StopTrainingSession", stop_body, SESSION_TYPE)
    job_filter = {"JobCategory": JOB_CATEGORY, "StatusEquals": "InProgress", "MaxResults": 100}
    for summary in paged("ListJobs", job_filter, "JobSummaries"):
        name = summary["JobName"]
        stop_body = {"JobName": name, "JobCategory": JOB_CATEGORY}
        check(mode, execution_id, stopped, notices, "job", summary["JobArn"], name, job_usage,
              "StopJob", stop_body, JOB_TYPE)
    if stopped or notices:
        subject = f"Budget Control ({mode}): {'stopped' if stopped else 'notice'}"
        sns.publish(TopicArn=NOTIFY_TOPIC_ARN, Subject=subject, Message="\n".join(stopped + notices))
    return {"mode": mode, "stopped": len(stopped)}
