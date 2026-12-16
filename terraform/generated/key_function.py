import json, os, threading, time, urllib.request, urllib.error, boto3
iam = boto3.client("iam")
sm = boto3.client("secretsmanager")
logs = boto3.client("logs")
CFG = json.loads(os.environ["CFG"])          # {secret ARN: {user, service, endpoint, path, headers}}
LIFETIME = int(os.environ["KEY_LIFETIME_DAYS"])
CUR, PEND = "kiro-otel:current-credential", "kiro-otel:pending-credential"
RETRY = ("Throttling", "ThrottlingException", "TooManyRequestsException", "ServiceFailure",
         "ServiceUnavailable", "InternalFailure", "NoSuchEntity", "ConcurrentModification")


def retry(fn, *a, **k):
    """IAM is eventually consistent: a user created seconds ago can be NoSuchEntity for a while."""
    for i in range(8):
        try:
            return fn(*a, **k)
        except Exception as e:
            code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
            if code not in RETRY or i == 7:
                raise
            time.sleep(min(2 ** i, 20))


def conf(sid):
    if sid in CFG:
        return sid, CFG[sid]
    arn = sm.describe_secret(SecretId=sid)["ARN"]
    return arn, CFG[arn]


def keys(c):
    r = retry(iam.list_service_specific_credentials, UserName=c["user"], ServiceName=c["service"])
    return sorted(r.get("ServiceSpecificCredentials", []), key=lambda k: k["CreateDate"])


def tag(sid, name):
    return {t["Key"]: t["Value"] for t in sm.describe_secret(SecretId=sid).get("Tags", [])}.get(name)


def create(sid, token):
    try:
        sm.get_secret_value(SecretId=sid, VersionId=token, VersionStage="AWSPENDING")
        return
    except sm.exceptions.ResourceNotFoundException:
        pass
    arn, c = conf(sid)
    ks = keys(c)
    if len(ks) >= 2:  # IAM allows two keys: keep the one Kiro uses now, delete the rest
        ids = [k["ServiceSpecificCredentialId"] for k in ks]
        keep = tag(sid, CUR)
        keep = keep if keep in ids else ids[-1]
        for i in ids:
            if i != keep:
                retry(iam.delete_service_specific_credential, UserName=c["user"], ServiceSpecificCredentialId=i)
    k = retry(iam.create_service_specific_credential, UserName=c["user"], ServiceName=c["service"],
              CredentialAgeDays=LIFETIME)["ServiceSpecificCredential"]
    value = {"OTEL_EXPORTER_OTLP_ENDPOINT": c["endpoint"],
             "OTEL_EXPORTER_OTLP_HEADERS": c["headers"].replace("__TOKEN__", k["ServiceCredentialSecret"])}
    sm.put_secret_value(SecretId=sid, ClientRequestToken=token, SecretString=json.dumps(value),
                        VersionStages=["AWSPENDING"])
    sm.tag_resource(SecretId=sid, Tags=[{"Key": PEND, "Value": k["ServiceSpecificCredentialId"]}])


def test(sid, token):
    arn, c = conf(sid)
    v = json.loads(sm.get_secret_value(SecretId=sid, VersionId=token, VersionStage="AWSPENDING")["SecretString"])
    h = dict(p.split("=", 1) for p in v["OTEL_EXPORTER_OTLP_HEADERS"].split(","))
    h["Content-Type"] = "application/json"
    body = b'{"resourceLogs":[]}' if c["path"] == "/v1/logs" else b'{"resourceMetrics":[]}'
    url = v["OTEL_EXPORTER_OTLP_ENDPOINT"].rstrip("/")
    url = url if url.endswith(c["path"]) else url + c["path"]
    err = None
    for _ in range(24):  # a new key can take a while to work
        try:
            if 200 <= urllib.request.urlopen(urllib.request.Request(url, data=body, headers=h, method="POST"),
                                             timeout=15).status < 300:
                return
        except urllib.error.HTTPError as e:
            err = "HTTP %s %s" % (e.code, e.read()[:200].decode("utf-8", "replace"))
        except Exception as e:  # timeout, DNS, connection reset
            err = type(e).__name__
        time.sleep(5)
    raise Exception("new key was not accepted by %s: %s" % (url, err))


def finish(sid, token):
    vs = sm.describe_secret(SecretId=sid)["VersionIdsToStages"]
    cur = next((v for v, s in vs.items() if "AWSCURRENT" in s), None)
    if cur != token:
        sm.update_secret_version_stage(SecretId=sid, VersionStage="AWSCURRENT",
                                       MoveToVersionId=token, RemoveFromVersionId=cur)
    pend = tag(sid, PEND)
    if pend:
        sm.tag_resource(SecretId=sid, Tags=[{"Key": CUR, "Value": pend}])
    # The previous key is kept until the next rotation, so requests signed with it still succeed.


def cleanup():
    for c in CFG.values():
        try:
            ks = keys(c)
        except iam.exceptions.NoSuchEntityException:
            continue
        for k in ks:
            try:
                iam.delete_service_specific_credential(UserName=c["user"],
                                                       ServiceSpecificCredentialId=k["ServiceSpecificCredentialId"])
            except iam.exceptions.NoSuchEntityException:
                pass


def bearer_on(group):
    if hasattr(logs, "put_bearer_token_authentication"):
        return logs.put_bearer_token_authentication(logGroupIdentifier=group, bearerTokenAuthenticationEnabled=True)
    # The runtime's boto3 predates the operation: send it signed by hand.
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest
    r = logs.meta.region_name
    url = "https://logs.%s.amazonaws.com/" % r
    d = json.dumps({"logGroupIdentifier": group, "bearerTokenAuthenticationEnabled": True}).encode()
    q = AWSRequest("POST", url, data=d, headers={"Content-Type": "application/x-amz-json-1.1",
                                                 "X-Amz-Target": "Logs_20140328.PutBearerTokenAuthentication"})
    SigV4Auth(boto3.Session().get_credentials().get_frozen_credentials(), "logs", r).add_auth(q)
    try:
        urllib.request.urlopen(urllib.request.Request(url, data=d, headers=dict(q.headers), method="POST"), timeout=30)
    except urllib.error.HTTPError as e:
        t = e.read().decode("utf-8", "replace")[:300]
        if "ResourceNotFound" in t:
            raise logs.exceptions.ResourceNotFoundException({"Error": {"Code": "ResourceNotFoundException",
                                                                       "Message": t}}, "PutBearerTokenAuthentication")
        raise Exception("PutBearerTokenAuthentication HTTP %s: %s" % (e.code, t))


def setup(group, stream):
    """Bearer token authentication and the stream, for a log group the stack did not create. Idempotent."""
    for i in range(10):  # a log group created moments ago may not be visible yet
        try:
            bearer_on(group)
            break
        except logs.exceptions.ResourceNotFoundException:
            if i == 9:
                raise Exception("log group %s does not exist" % group)
            time.sleep(3)
    try:
        logs.create_log_stream(logGroupName=group, logStreamName=stream)
    except logs.exceptions.ResourceAlreadyExistsException:
        pass


def send(ev, cx, status, reason="", data=None):
    b = json.dumps({"Status": status, "PhysicalResourceId": ev.get("PhysicalResourceId", ev["LogicalResourceId"]),
                    "Reason": (reason or cx.log_stream_name)[:500], "StackId": ev["StackId"],
                    "RequestId": ev["RequestId"], "LogicalResourceId": ev["LogicalResourceId"],
                    "Data": data or {}}).encode()
    for i in range(5):
        try:
            urllib.request.urlopen(urllib.request.Request(ev["ResponseURL"], data=b, method="PUT",
                                                          headers={"Content-Type": ""}), timeout=30)
            return
        except Exception as e:
            print("response not sent, retrying:", e)
            time.sleep(2 ** i)


def run(op, action, p):
    if op == "cleanup" and action == "delete":
        cleanup()
    elif op == "setup" and action != "delete":
        setup(p["LogGroupName"], p["LogStreamName"])


def handler(ev, cx):
    if "Step" in ev:  # Secrets Manager rotation
        sid, token, step = ev["SecretId"], ev["ClientRequestToken"], ev["Step"]
        print("rotation", step, sid)
        {"createSecret": create, "testSecret": test, "finishSecret": finish}.get(step, lambda s, t: None)(sid, token)
        return
    if "tf" in ev:  # Terraform aws_lambda_invocation (lifecycle_scope = "CRUD")
        run(ev["op"], ev["tf"]["action"], ev)
        return {"ok": True}
    # CloudFormation custom resource: always answer, also when the function is about to time out
    done = threading.Event()
    def late():
        if not done.is_set():
            done.set()
            send(ev, cx, "FAILED", "timed out; see " + cx.log_stream_name)
    t = threading.Timer(max(cx.get_remaining_time_in_millis() / 1000.0 - 10, 1), late)
    t.daemon = True
    t.start()
    try:
        op = {"Custom::KeyCleanup": "cleanup", "Custom::LogGroupSetup": "setup"}[ev["ResourceType"]]
        run(op, ev["RequestType"].lower(), ev["ResourceProperties"])
        status, why = "SUCCESS", ""
    except Exception as e:
        print(e)
        status, why = "FAILED", str(e)
    t.cancel()
    if not done.is_set():
        done.set()
        send(ev, cx, status, why)
