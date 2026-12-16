"""Offline checks. Run: python3 -m unittest discover -s tests"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import types
import unittest
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
import build_template  # noqa: E402


def load_yaml(text):
    import yaml  # PyYAML

    class Loader(yaml.SafeLoader):
        pass

    def tag(loader, suffix, node):
        if isinstance(node, yaml.ScalarNode):
            return {suffix: loader.construct_scalar(node)}
        if isinstance(node, yaml.SequenceNode):
            return {suffix: loader.construct_sequence(node, deep=True)}
        return {suffix: loader.construct_mapping(node, deep=True)}

    Loader.add_multi_constructor("!", tag)
    return yaml.load(text, Loader=Loader)


def kiro_module():
    """Load the Kiro policy Lambda code with botocore stubbed (merge() needs no AWS)."""
    for m in ("botocore", "botocore.session", "botocore.auth", "botocore.awsrequest"):
        mod = types.ModuleType(m)
        mod.SigV4Auth = mod.AWSRequest = object
        sys.modules.setdefault(m, mod)
    ns = {}
    exec(build_template.KIRO_LAMBDA, ns)
    return ns


ON = {
    "user_activity_report.enabled": "true",
    "user_activity_report.otel_export": "true",
    "user_activity_report.otel_secret_arn": '"arn:metrics"',
    "user_activity_report.otel_protocol": "http/protobuf",
    "user_activity_report.otel_temporality": "delta",
    "realtime_event_export.enabled": "true",
    "realtime_event_export.secret_arn": '"arn:events"',
}


class TemplateTest(unittest.TestCase):
    def test_committed_template_is_current(self):
        with open(os.path.join(ROOT, "template", "kiro-observability.yaml"), encoding="utf-8") as f:
            self.assertEqual(f.read(), build_template.template(),
                             "run: python3 src/build_template.py template > template/kiro-observability.yaml")

    def test_size_fits_inline_deploy(self):
        self.assertLess(len(build_template.template().encode()), 51200)

    def test_parts_parse(self):
        t = load_yaml(build_template.template())
        body = t["Resources"]["Dashboard"]["Properties"]["DashboardBody"]["Sub"][0]
        self.assertEqual(set(re.findall(r"\$\{[^}]+\}", body)), {"${AWS::Region}", "${LogGroupResolved}"})
        self.assertGreater(len(json.loads(body)["widgets"]), 20)
        for name in ("KeyFunction", "KiroPolicyFunction"):
            compile(t["Resources"][name]["Properties"]["Code"]["ZipFile"], name, "exec")
        cfg = t["Resources"]["KeyFunction"]["Properties"]["Environment"]["Variables"]["CFG"]["Sub"][0]
        json.loads(re.sub(r"\$\{[^}]+\}", "x", cfg))

    def test_terraform_files_are_current(self):
        for name, body in build_template.terraform_files().items():
            with open(os.path.join(ROOT, build_template.GENERATED, name), encoding="utf-8") as f:
                self.assertEqual(f.read(), body, "run: python3 src/build_template.py terraform")
        compile(build_template.KEY_LAMBDA, "key", "exec")
        compile(build_template.KIRO_LAMBDA, "kiro", "exec")

    def test_saved_query_numbers_are_stable(self):
        # Query1..Query5 existed in the first release; their numbers must not move (see QUERIES).
        first = ["Credits by user", "Credits by model", "Top sessions", "Tool calls by outcome", "Latest events"]
        self.assertEqual([n for n, _ in build_template.QUERIES[:5]], first)

    def test_dashboard_layout(self):
        cells = set()
        for w in build_template.dashboard()["widgets"]:
            self.assertLessEqual(w["x"] + w["width"], 24, w["properties"].get("title"))
            for x in range(w["x"], w["x"] + w["width"]):
                for y in range(w["y"], w["y"] + w["height"]):
                    self.assertNotIn((x, y), cells, "widgets overlap at %s" % ((x, y),))
                    cells.add((x, y))

    def test_credit_pool_widgets(self):
        titles = [w["properties"].get("title", "") for w in build_template.dashboard()["widgets"]]
        for want in ("Credits by plan", "Daily credits by plan"):
            self.assertIn(want, titles)
        near = next(w for w in build_template.dashboard()["widgets"]
                    if w["properties"].get("title", "").startswith("Users at 80%"))
        self.assertIn("usage_limit < 999999", near["properties"]["query"])

    @unittest.skipUnless(shutil.which("terraform"), "terraform not installed")
    def test_terraform_validates(self):
        d = os.path.join(ROOT, "terraform")
        env = dict(os.environ, AWS_REGION="us-east-1")
        subprocess.run(["terraform", "init", "-backend=false", "-input=false", "-no-color"], cwd=d, env=env,
                       check=True, capture_output=True)
        r = subprocess.run(["terraform", "validate", "-no-color"], cwd=d, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_promql_windows_fit_31_days(self):
        # CloudWatch counts the range selector toward the 31-day query limit; the dashboard spans 30 days.
        for w in build_template.dashboard()["widgets"]:
            if w["type"] == "chart":
                q = w["properties"]["data"]["queries"][0]["query"]
                self.assertNotRegex(q, r"\[(?:[2-9]|\d\d+)d\]", q)


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.k = kiro_module()

    def test_keeps_everything_else(self):
        base = ('version: "0.1"\nrules:\n  - id: a\n    capability: model_use\n    effect: allow\n'
                'settings:\n  default_model: !replace "auto"   # keep\n  user_activity_report.otel_export: false\n'
                '  # comment\n\nmetadata:\n  name: x\n')
        out = self.k["merge"](base, ON)
        self.assertIn('default_model: !replace "auto"   # keep', out)
        self.assertIn("  user_activity_report.otel_export: true\n", out)
        self.assertIn("  # comment\n  user_activity_report.enabled: true", out)
        self.assertTrue(out.endswith("\n\nmetadata:\n  name: x\n"))
        self.assertTrue(out.startswith('version: "0.1"\nrules:\n  - id: a\n'))

    def test_idempotent_and_quote_insensitive(self):
        out = self.k["merge"]("settings:\n  a: 1\n", ON)
        self.assertEqual(self.k["merge"](out, ON), out)
        unquoted = out.replace('"arn:metrics"', "arn:metrics")
        self.assertEqual(self.k["merge"](unquoted, ON), unquoted)

    def test_adds_settings_block_and_keeps_indent(self):
        self.assertIn("\nsettings:\n  user_activity_report.enabled: true", self.k["merge"]("rules: []\n", ON))
        self.assertIn("\n    realtime_event_export.enabled: true",
                      self.k["merge"]('settings:\n    default_model: "auto"\n', ON))

    def test_refuses_inline_settings(self):
        with self.assertRaises(Exception):
            self.k["merge"]("settings: {a: 1}\n", ON)


class HTTPErr(urllib.error.HTTPError):
    def __init__(self, code, body):
        super().__init__("https://x", code, "err", {}, io.BytesIO(body.encode()))


class RobustnessTest(unittest.TestCase):
    def setUp(self):
        self.k = kiro_module()

    def test_error_kind(self):
        self.assertEqual(self.k["kind"]('{"__type":"com.amazon.x#ThrottlingException","message":"slow"}'),
                         "ThrottlingException")
        self.assertEqual(self.k["kind"]("(Service: KiroEnterpriseManagement) ConflictException: changed"),
                         "ConflictException")

    def test_choose_policy(self):
        one = [{"resourceId": "a", "associatedScopes": [{"scopeType": "PROFILE", "scopeId": "P1"}]},
               {"resourceId": "b", "associatedScopes": []}]
        self.assertEqual(self.k["choose"](one), "a")
        with self.assertRaisesRegex(Exception, "No Controls policy is assigned"):
            self.k["choose"]([{"resourceId": "b", "associatedScopes": []}])
        two = one + [{"resourceId": "c", "associatedScopes": [{"scopeType": "PROFILE", "scopeId": "P2"}]}]
        with self.assertRaisesRegex(Exception, "2 policies"):
            self.k["choose"](two)
        self.assertEqual(self.k["choose"](two, "P2"), "c")

    def em_with(self, answers):
        """Run em() against a list of answers: an exception to raise or a body to return."""
        k = self.k
        calls = []

        class Creds:
            def get_credentials(self):
                return self

            def get_frozen_credentials(self):
                return None

        class Req:
            def __init__(self, *a, **kw):
                self.headers = {}

        class Resp:
            def __init__(self, b):
                self.b = b

            def read(self):
                return self.b

        def urlopen(req, timeout=None):
            calls.append(1)
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return Resp(a)

        k["botocore"] = types.SimpleNamespace(session=types.SimpleNamespace(get_session=lambda: Creds()))
        k["AWSRequest"] = Req
        k["SigV4Auth"] = lambda *a: types.SimpleNamespace(add_auth=lambda q: None)
        k["time"] = types.SimpleNamespace(sleep=lambda s: None)
        k["urllib"].request.urlopen, saved = urlopen, k["urllib"].request.urlopen
        try:
            return k["em"]("ListEnterpriseManagementResources"), len(calls)
        finally:
            k["urllib"].request.urlopen = saved

    def test_em_retries_throttling_and_5xx(self):
        out, n = self.em_with([HTTPErr(400, '{"__type":"ThrottlingException"}'), HTTPErr(503, "busy"),
                               b'{"resources": []}'])
        self.assertEqual((out, n), ({"resources": []}, 3))

    def test_em_not_found_and_conflict(self):
        self.assertEqual(self.em_with([HTTPErr(400, '{"__type":"ResourceNotFoundException"}')])[0], None)
        with self.assertRaises(self.k["Conflict"]):
            self.em_with([HTTPErr(400, '{"__type":"ConflictException"}')])
        with self.assertRaisesRegex(Exception, "HTTP 400"):
            self.em_with([HTTPErr(400, '{"__type":"ValidationException"}')])

    def test_apply_retries_on_conflict(self):
        k = self.k
        n = []

        def apply1(p, kv, publish, guard):
            n.append(1)
            if len(n) < 3:
                raise k["Conflict"]("changed")
            return "rid", "7"
        k["apply1"], k["time"] = apply1, types.SimpleNamespace(sleep=lambda s: None)
        self.assertEqual(k["apply"]({}, {}), ("rid", "7"))
        self.assertEqual(len(n), 3)


if __name__ == "__main__":
    unittest.main()
