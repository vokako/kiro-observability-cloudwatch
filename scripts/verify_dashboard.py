#!/usr/bin/env python3
"""Run every widget of the deployed Kiro dashboard against your data, and say which ones work.

    python3 scripts/verify_dashboard.py --region us-east-1 [--dashboard Kiro-Usage-us-east-1] [--days 30]

For each log widget it runs the widget's Logs Insights query; for each PromQL widget it runs the query on the
CloudWatch PromQL API. It prints one line per widget (OK with the row count, EMPTY, or ERROR with the message) and a
summary of the plans in the data (subscription tiers, POOLING, and limit 999999 = shared pool with no own limit).
It reads only. It needs logs:StartQuery, logs:GetQueryResults, cloudwatch:GetDashboard and the PromQL query action.
Exit code 1 if any widget returns an error.
"""
import argparse
import json
import sys
import time
import urllib.parse
import urllib.request

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest


def logs_query(logs, group, query, start, end):
    qid = logs.start_query(logGroupNames=[group], startTime=start, endTime=end, queryString=query)["queryId"]
    for _ in range(120):
        r = logs.get_query_results(queryId=qid)
        if r["status"] in ("Complete", "Failed", "Cancelled", "Timeout"):
            if r["status"] != "Complete":
                raise Exception("query %s" % r["status"])
            return [{c["field"]: c["value"] for c in row} for row in r["results"]]
        time.sleep(1)
    raise Exception("query did not finish")


def promql(session, region, query, start, end, step):
    url = "https://monitoring.%s.amazonaws.com/api/v1/query_range" % region
    body = urllib.parse.urlencode({"query": query, "start": start, "end": end, "step": step}).encode()
    req = AWSRequest("POST", url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    SigV4Auth(session.get_credentials().get_frozen_credentials(), "monitoring", region).add_auth(req)
    try:
        out = json.loads(urllib.request.urlopen(urllib.request.Request(url, data=body, headers=dict(req.headers),
                                                                       method="POST"), timeout=60).read())
    except urllib.error.HTTPError as e:
        raise Exception("HTTP %s %s" % (e.code, e.read()[:300].decode("utf-8", "replace")))
    if out.get("status") != "success":
        raise Exception(str(out)[:300])
    return out["data"]["result"]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--region", required=True)
    ap.add_argument("--dashboard")
    ap.add_argument("--days", type=int, default=30)
    a = ap.parse_args()
    s = boto3.Session(region_name=a.region)
    name = a.dashboard or "Kiro-Usage-%s" % a.region
    body = json.loads(s.client("cloudwatch").get_dashboard(DashboardName=name)["DashboardBody"])
    logs = s.client("logs")
    end = int(time.time())
    start = end - a.days * 86400
    errors = 0
    group = None
    print("Dashboard %s, last %d days" % (name, a.days))
    for w in body["widgets"]:
        p = w.get("properties", {})
        title = p.get("title", "")
        try:
            if w["type"] == "log":
                src, q = p["query"].split("|", 1)
                group = src.split("'")[1]
                rows = logs_query(logs, group, q.strip(), start, end)
                n = len(rows)
            elif w["type"] == "chart" and p.get("data"):
                q = p["data"]["queries"][0]["query"]
                n = len(promql(s, a.region, q, start, end, p["data"]["queries"][0].get("step", 86400)))
            else:
                continue
            print("  %-6s %4d  %s" % ("OK" if n else "EMPTY", n, title))
        except Exception as e:
            errors += 1
            print("  ERROR       %s: %s" % (title, str(e)[:200]))
    if group:
        rows = logs_query(logs, group, 'filter eventName = "kiro.chat.message" '
                          "| stats count(*) as requests, count_distinct(attributes.kiro.user.id) as users, "
                          "min(attributes.kiro.usage.limit) as min_limit, max(attributes.kiro.usage.limit) as max_limit, "
                          "sum(attributes.kiro.credits.overage) as overage by attributes.kiro.subscription.tier",
                          start, end)
        print("Plans in the data:")
        for r in rows or [{"attributes.kiro.subscription.tier": "(no requests)"}]:
            t = r.get("attributes.kiro.subscription.tier", "")
            kind = "credit pooling" if t == "POOLING" else "" if t.startswith("(") or not t else "subscription"
            print("  %-9s %-15s requests %s, users %s, limit %s-%s, overage %s" % (
                t, kind, r.get("requests", "-"), r.get("users", "-"), r.get("min_limit", "-"),
                r.get("max_limit", "-"), r.get("overage", "-")))
    print("%d widget(s) with errors" % errors)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
