# Agent guide: deploy Kiro observability with the user

This file is for an AI agent (Kiro, Claude Code, Codex or similar) that helps a person deploy this project.
Read it before you run anything. Work **with** the user: explain each step in plain words, ask before every
step that changes their AWS account or their Kiro policy, and stop when they say stop.

What the project does, in one paragraph you can say to the user:

> Kiro can send two kinds of usage data out of its service: real-time events (one record per model request and per
> tool call) and daily metrics (one point per user per day). This project creates what your AWS account needs to
> receive them in Amazon CloudWatch: a log group, two write-only IAM users, API keys that rotate every 30 days,
> two Secrets Manager secrets that Kiro reads, and a dashboard. It can also switch the two exports on in your
> Kiro Controls policy, changing only those seven settings. Nothing is installed on developer machines, and the
> data carries no prompts, answers or code.

## 1. Choose the path with the user

Ask these two questions, in the user's language, and explain the choices. Do not choose for them.

**Question 1: which tool?**

| Choice | Pick it when | What they get |
|---|---|---|
| CloudFormation (default) | They have no strong preference, or they use the AWS console | One stack, `template/kiro-observability.yaml`, deployed by `scripts/deploy.sh` |
| Terraform | Their team manages AWS with Terraform | The module in `terraform/`, with the same resources and the same Lambda code |

**Question 2: who runs the commands?**

| Choice | Pick it when | What you do |
|---|---|---|
| Automatic | You have AWS credentials for their account in this session and they agree | You run the checks and the deployment, showing each command before you run it |
| Manual | You have no credentials there, or their rules say a person must run changes | You prepare the files and print the exact commands; they run them and paste the output back to you |

Also ask, or find out with read-only calls:

1. The AWS account and Region of their Kiro profile. Only `us-east-1` and `eu-central-1` work.
2. Whether the stack should change their Kiro Controls policy (`ConfigureKiroPolicy`, default yes) or they will
   add the seven settings themselves.
3. Whether they already have a log group for Kiro events they want to reuse.
4. For Terraform: where they keep Terraform state.

## 2. Explain the flow before you start

Show the user this flow and say how long it takes (about 5 minutes):

1. **Check** (read-only): credentials, Region, the Kiro Controls policy, names already in use.
2. **Create** the AWS resources: KMS key, log group, two IAM users, two secrets, two Lambda functions, the dashboard.
3. **First key rotation**: the key function creates one CloudWatch API key per secret and tests it.
4. **Kiro policy** (if they chose it): the policy function merges seven settings into the policy file, validates
   it and publishes a new revision. Every user of the profile gets it within about five minutes.
5. **Verify**: one Kiro request, then a Logs Insights query shows the event.

Tell them what is changed in the policy, before step 4:

```yaml
settings:
  user_activity_report.enabled: true
  user_activity_report.otel_export: true
  user_activity_report.otel_secret_arn: "<metrics secret ARN>"
  user_activity_report.otel_protocol: http/protobuf
  user_activity_report.otel_temporality: delta
  realtime_event_export.enabled: true
  realtime_event_export.secret_arn: "<events secret ARN>"
```

Everything else in the policy (rules, other settings, comments) stays as it is. Undo is in the Kiro console under
Controls, Actions, Revision history, or by deleting the stack (it turns the two exports off).

## 3. Check (always, both paths)

Run these read-only calls yourself on the automatic path, or give them to the user on the manual path.

```bash
export AWS_REGION=us-east-1        # or eu-central-1, the Region of the Kiro profile
aws sts get-caller-identity
aws kiro-em --endpoint-url https://management.$AWS_REGION.kiro.dev list-enterprise-management-resources
aws cloudformation describe-stacks --stack-name kiro-observability   # "does not exist" is fine
```

Read the policy list:

| What you see | What to tell the user |
|---|---|
| Exactly one resource with a `PROFILE` scope | Good. This is the policy that will change. Say its name and ID. |
| None | The profile has no Controls policy yet. They create and assign one in the Kiro console under Controls, or deploy with `ConfigureKiroPolicy=false`. |
| More than one | Ask which profile or policy, then pass `KiroPolicyId` or `KiroProfileId`. |
| `AccessDenied` | Their role can't read Kiro Enterprise Management. Ask for a role with the Kiro administrator permissions. |

Also check for an open draft (`get-enterprise-management-resource --revision DRAFT`). If someone has an
unpublished draft, the deployment stops rather than publish it. Ask the user whether to publish or discard it first.

## 4. Deploy

### CloudFormation, automatic

```bash
REGION=$AWS_REGION ./scripts/deploy.sh                       # defaults
REGION=$AWS_REGION ./scripts/deploy.sh ConfigureKiroPolicy=false
```

`deploy.sh` repeats the checks, cleans up a stack left in `ROLLBACK_COMPLETE`, reuses a log group kept from an
earlier deployment, and prints the reasons if the deployment fails. Show the user its outputs, especially
`DashboardUrl` and `KiroPolicyResult` (the new policy revision, or `unchanged`).

### CloudFormation, manual

Generate the template and give the user either the console steps or the command:

```bash
python3 src/build_template.py template > template/kiro-observability.yaml
```

Console: CloudFormation, Create stack, Upload a template file, choose `template/kiro-observability.yaml`, keep the
defaults (or the values you agreed), tick the IAM acknowledgement, Create. When the stack reads `CREATE_COMPLETE`,
open the `DashboardUrl` output. If it reads `ROLLBACK_COMPLETE`, ask the user to paste the failed events
(Events tab, filter `FAILED`) and use the troubleshooting table in the README.

### Terraform, automatic

```bash
python3 src/build_template.py terraform     # refreshes terraform/generated/ (already committed)
cd terraform
cp terraform.tfvars.example terraform.tfvars   # write the values you agreed with the user
terraform init
terraform plan                                  # show the plan to the user and wait for a yes
terraform apply
terraform output
```

Set `create_log_group = false` when the log group already exists. A second `terraform plan` must say
"No changes"; tell the user if it does not.

### Terraform, manual

Write `terraform/terraform.tfvars` with the agreed values, then give the user the same commands to run in their
own terminal, with the backend they use for state. Ask them to paste the `terraform plan` summary and the final
`terraform output`.

## 5. Verify with the user

1. Ask the user to send one request from Kiro IDE or CLI.
2. In CloudWatch, Logs, Log Analytics, on log group `/kiro/otel-events`, run:
   ```
   filter eventName = "kiro.chat.message"
   | stats count(*) by attributes.kiro.model.name
   ```
   Records arrive within seconds of the request, after the policy reaches the profile (up to about five minutes).
3. Run the read-only checker and show the user its output. Every widget should read OK or EMPTY, never ERROR.
   EMPTY is expected for daily-metric widgets until the first 00:30 UTC export, and for tool widgets until a
   tool has run.
   ```bash
   python3 scripts/verify_dashboard.py --region $AWS_REGION --days 30
   ```
4. Open the dashboard. Daily metrics appear after the next 00:30 UTC.
5. For credit pooling profiles, `attributes.kiro.subscription.tier` reads `POOLING`, and a usage limit of `999999`
   means the user draws on the shared pool. Pool balance and purchases stay in the Kiro console.

## 6. Remove

Ask before you remove anything.

```bash
aws cloudformation delete-stack --region $AWS_REGION --stack-name kiro-observability   # CloudFormation
terraform destroy                                                                     # Terraform
```

Both turn the two exports off in the Kiro policy (only if they still point at this deployment's secrets), delete
the API keys, users, secrets, functions and dashboard, and keep the log group and its data.

## Rules for the agent

- Never print, log or paste an API key or secret value. Read secrets only by name or ARN.
- Ask before: creating or updating the stack, `terraform apply`, publishing a Kiro policy, deleting anything.
- Change nothing in the Kiro policy beyond the seven settings above. Do not publish someone else's draft.
- Do not grant broader permissions to make a step pass. If a step is denied, tell the user which action was
  denied and who can grant it.
- If the deployment fails, read the failed events and the function logs
  (`/aws/lambda/<stack>-KeyFunction-*`, `/aws/lambda/<stack>-KiroPolicyFunction-*`), explain the cause in one or
  two sentences, and propose the fix from the README troubleshooting table.
- Keep the user informed in their language, one step at a time.
