# render-ecr-oidc

A Render cron job that keeps a Render **registry credential** for AWS ECR valid. It needs no long-lived AWS keys.

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/render-examples/render-ecr-oidc)

Every 3 hours it:

1. Authenticates to AWS through [Render's managed OIDC](https://render.com/docs/oidc). boto3 reads `AWS_ROLE_ARN` and the Render-provided `AWS_WEB_IDENTITY_TOKEN_FILE`.
2. Calls `ecr:GetAuthorizationToken`. The token lasts 12 hours.
3. Updates the Render registry credential through `PATCH /v1/registrycredentials/{id}`. If no credential with that name exists yet, it creates one.

## Why this design

Render's OIDC doesn't cover image pulls: per the [OIDC docs](https://render.com/docs/oidc#limitations), "OIDC auth does not currently enable image-backed services to pull private images from AWS ECR." So a registry credential has to be refreshed more often than every 12 hours.

**Why a cron job and not cron plus a workflow:** Workflows have [no native scheduling](https://render.com/docs/workflows), so you'd need a cron job to trigger them anyway. The work is three API calls that finish in a few seconds. A workflow would add a second service, the Render SDK and another failure point, and wouldn't add any durability. The cron job alone gets its durability from:

- **A 3-hour schedule against a 12-hour token.** Up to three runs in a row can fail and the token is still valid, so an outage of a few hours at AWS or Render fixes itself on the next good run. Runs take under a minute, so the extra runs cost almost nothing.
- **Retries inside each run.** boto3 uses its standard retry mode, and Render API calls retry on 429 and 5xx with backoff.
- **A non-zero exit on failure.** Render marks the run failed, so Render's failure notifications fire. You can also get a [Slack message](#slack-notifications-optional) for each failed run.
- **At most one active run at a time.** Render guarantees this for cron jobs.
- **Idempotent runs.** The credential is found by name, then created or patched. Re-running is always safe.

## Setup

### What OIDC needs on each side

Render signs a short-lived token for the cron job. AWS trades it for temporary credentials, but only if an IAM role trusts Render as an identity provider.

| Side | What you set up |
|---|---|
| **Render** | A **Pro** workspace or higher. Render has no OIDC toggle: setting `AWS_ROLE_ARN` on the service is enough. Render then injects `AWS_WEB_IDENTITY_TOKEN_FILE` at deploy time. Don't set that variable yourself: a manual value can conflict with the one Render manages. On a Hobby workspace, Render provides no token and every run fails. |
| **AWS** | An IAM **OpenID Connect identity provider** for your Render workspace, and an **IAM role** whose trust policy allows that provider to assume it for this cron job only. |

You'll need:

- Your Render workspace ID (`tea-...`). It's at the top of the workspace's **Settings** page.
- Your AWS account ID and the ECR region.
- A role name of your choice, for example `render-ecr-token-refresh`.
- AWS access that can create IAM identity providers and roles.

### Steps

1. **Add the OIDC identity provider in AWS.**
   - Console: **IAM › Identity providers › Add provider**. Choose **OpenID Connect**, set the provider URL to `https://oidc.render.com/<WORKSPACE_ID>` and the audience to `sts.amazonaws.com`, then click **Add provider**.
   - CLI:
     ```bash
     aws iam create-open-id-connect-provider \
       --url https://oidc.render.com/<WORKSPACE_ID> \
       --client-id-list sts.amazonaws.com
     ```
   You need one provider per Render workspace in each AWS account. If one already exists, reuse it.

2. **Deploy the Blueprint** (`render.yaml`) with the button above, or from **New › Blueprint** in the dashboard. It asks for the env vars marked `sync: false`:

   | Var | Value |
   |---|---|
   | `AWS_ROLE_ARN` | `arn:aws:iam::<AWS_ACCOUNT_ID>:role/<ROLE_NAME>`. The role doesn't exist yet, but its ARN is predictable. |
   | `AWS_REGION` | ECR region, e.g. `us-east-1` |
   | `RENDER_API_KEY` | A scoped Render API key for this workspace with **Workspaces: Read & write** (this covers registry credentials) |
   | `RENDER_WORKSPACE_ID` | `tea-...` (owner of the credential) |

   Optional vars:

   | Var | Value |
   |---|---|
   | `REGISTRY_CREDENTIAL_NAME` | Credential name to find or create. Defaults to `aws-ecr`. |
   | `REGISTRY_CREDENTIAL_ID` | Patch this credential ID directly and skip the lookup. |
   | `SLACK_BOT_TOKEN`, `SLACK_CHANNEL` | Post a Slack message when a run fails. See [Slack notifications](#slack-notifications-optional). Leave both empty to skip. |

   Because `AWS_ROLE_ARN` is set from the first deploy, Render injects the OIDC token right away. Runs fail until the role exists (step 3). Copy the cron job's ID (`crn-...`) from the dashboard for the next step.

3. **Create the IAM role in AWS.** Fill in the placeholders in both policy files:

   | File | Placeholders |
   |---|---|
   | [`aws/trust-policy.json`](aws/trust-policy.json) | `<AWS_ACCOUNT_ID>`, `<WORKSPACE_ID>` (4 places), `<CRON_SERVICE_ID>` |
   | [`aws/permissions-policy.json`](aws/permissions-policy.json) | `<REGION>`, `<AWS_ACCOUNT_ID>` |

   Then create the role with the name you picked in step 2:
   - Console: **IAM › Roles › Create role › Custom trust policy**. Paste the trust policy, then add the permissions policy as an inline policy.
   - CLI:
     ```bash
     aws iam create-role --role-name <ROLE_NAME> \
       --assume-role-policy-document file://aws/trust-policy.json
     aws iam put-role-policy --role-name <ROLE_NAME> \
       --policy-name ecr-token-refresh \
       --policy-document file://aws/permissions-policy.json
     ```

   About the policies:
   - The trust policy only lets this cron job assume the role. Render's subject format is `workspace:<WORKSPACE_ID>:environment:<ENVIRONMENT_ID or default>:service:<SERVICE_ID>`. Cron job IDs start with `crn-`, not `srv-` as in Render's examples. The policy uses `environment:*` so it works whether or not the job is in an environment.
   - The ECR pull permissions aren't used by this job. They're there because an ECR token carries the permissions of the role that requested it, and Render pulls images with that token. To limit which repositories Render can pull, narrow `repository/*`.

4. **Trigger a run** from the cron job's page in the dashboard. The logs should show `got ECR token` and then `created registry credential`.

5. **Use the credential.** Create or update your image-backed services with the image URL `<AWS_ACCOUNT_ID>.dkr.ecr.<REGION>.amazonaws.com/<REPO>:<TAG>` and the `aws-ecr` registry credential.

If you add or change `AWS_ROLE_ARN` later, redeploy the cron job so Render injects the token.

### Official docs

- Render: [OIDC](https://render.com/docs/oidc), [Deploying a prebuilt image and registry credentials](https://render.com/docs/deploying-an-image), [Cron jobs](https://render.com/docs/cronjobs), [Blueprints](https://render.com/docs/infrastructure-as-code), [API keys](https://render.com/docs/api)
- AWS: [Create an OIDC identity provider](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_create_oidc.html), [Create a role for OIDC federation](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_create_for-idp_oidc.html), [ECR registry authentication](https://docs.aws.amazon.com/AmazonECR/latest/userguide/registry_auth.html), [`create-open-id-connect-provider` CLI reference](https://docs.aws.amazon.com/cli/latest/reference/iam/create-open-id-connect-provider.html)

## Slack notifications (optional)

The job can post to Slack when a refresh fails. It posts one message for each failed run, so a failure that lasts gets a new message every 3 hours until it's fixed. Successful runs post nothing.

Each message shows:

- **What failed:** the step that failed (configuration, the Render credential lookup, the AWS token request, or the credential update) and the error.
- **Last good refresh**, and **when the token expires**: 12 hours after the last good refresh. Times show in each reader's own time zone, with how long is left. If the token has already expired, the headline says so, because image pulls are failing.
- A link to the cron job in the Render Dashboard.

A failed Slack post never fails the run. The job logs the reason, with a hint for common Slack errors, and carries on.

### Set it up

You need two values: a Slack app's **bot token** (`xoxb-...`) and a **channel ID** (`C...`). If you already have a Slack app with the `chat:write` scope, for example the one for [render-maintenance-scheduler](https://github.com/render-examples/render-maintenance-scheduler), you can reuse its bot token: add the app to the channel and skip to step 4.

1. **Create the app.** Go to [api.slack.com/apps](https://api.slack.com/apps), click **Create New App**, choose **From a manifest**, and pick your workspace. On the **YAML** tab, paste:

   ```yaml
   display_information:
     name: ECR Token Refresh
     description: Warns when the Render registry credential for AWS ECR fails to refresh.
   features:
     bot_user:
       display_name: ECR Token Refresh
       always_online: false
   oauth_config:
     scopes:
       bot:
         - chat:write
   settings:
     org_deploy_enabled: false
     socket_mode_enabled: false
     token_rotation_enabled: false
   ```

   The only permission it needs is `chat:write`, which lets it post in channels it's a member of. It can't read messages.

2. **Install it and copy the token.** Open **OAuth & Permissions**, click **Install to Workspace**, then **Allow**. Some workspaces need an admin to approve the app first. Copy the **Bot User OAuth Token** (`xoxb-...`): this is `SLACK_BOT_TOKEN`. Treat it like a password, and enter it only in the Render Dashboard.
3. **Add the app to a channel.** In the channel, send `/invite @ECR Token Refresh`.
4. **Copy the channel ID.** Click the channel name, and at the bottom of the **About** tab copy the **Channel ID**, for example `C0123456789`. This is `SLACK_CHANNEL`.
5. **Set both env vars** on the cron job's **Environment** page, and choose **Save and deploy**. Runs only see new env vars after a deploy. To check the setup, set `REGISTRY_CREDENTIAL_ID` to `rgc-test`, trigger a run, and look for a message about the credential lookup. Then delete `REGISTRY_CREDENTIAL_ID`, or set it back to its old value.

If only one of the two vars is set, the job logs a warning and doesn't post.

## Notes

- The token belongs to one region. To pull from several regions, run one cron job per region, each with its own credential name.
- `RENDER_API_KEY` is the only long-lived secret, and Render's API has no OIDC equivalent. Store it only in this service's env. Use a scoped key, not a classic one: a classic key carries your full member role in every workspace you belong to. Scoped keys don't expire, so rotate this one yourself.
- Services that use the credential don't need a redeploy after a refresh. The API reference says services "must be redeployed to use updated values", but testing showed Render reads the credential's current value every time it pulls:
  - **Creating a deploy:** Render looks up the image with the current credential. With a bad token, the API rejects the deploy with a 400 (`could not be fetched`).
  - **Deploying:** a deploy right after a refresh pulled a new tag with the new token. The service was never redeployed to pick it up.
  - **Restarting:** a restart pulls the image again. With a bad token it failed with `image_pull_failed`, and the old instance kept serving. After a refresh, the next restart succeeded.
- **If the credential goes stale**, instances that are already running keep serving. But deploys, restarts and probably instance replacements fail until a refresh succeeds. Turn on Render's failure notifications for the cron job, or [Slack notifications](#slack-notifications-optional). After the first failed run, you have about 9 hours to fix it before the last good token expires.
- The job runs on the **Starter** cron plan, 8 runs a day, each under a minute.

## Troubleshooting

Each run logs lines prefixed `[ecr-refresh]`.

| Error | Cause |
|---|---|
| `AWS_WEB_IDENTITY_TOKEN_FILE not set` | OIDC isn't available to the service. The usual cause is a Hobby workspace: upgrade it to Pro or higher. After the upgrade, the next run gets the token without a redeploy. If the workspace is already Pro, check that `AWS_ROLE_ARN` is set, and redeploy. |
| `No OpenIDConnect provider found in your account for https://oidc.render.com/...` | The provider URL in IAM doesn't match your workspace exactly. Check the `tea-...` ID, and that the provider is in the same AWS account as the role. |
| `AccessDenied` on `AssumeRoleWithWebIdentity` | The trust policy doesn't match the token. Check the OIDC provider URL, the `aud` value, and that the `sub` condition uses the cron job's `crn-` ID. |
| `AccessDeniedException` on `GetAuthorizationToken` | The role is missing `ecr:GetAuthorizationToken`. |
| `Slack post failed: ...` | The log line ends with a hint. Usually the app isn't in the channel (`not_in_channel`), the channel ID is wrong (`channel_not_found`), or the token is wrong (`invalid_auth`). |
| `401` or `403` from `/registrycredentials` | `RENDER_API_KEY` is wrong, revoked, or scoped to another workspace, or it lacks **Workspaces: Read & write**. |
| `image_pull_failed` on a service | The credential is stale or the role can't read that repository. Check the cron job's last runs, and the repository ARN in the permissions policy. |

## License

[MIT](LICENSE)
