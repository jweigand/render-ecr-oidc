# render-ecr-oidc

A Render cron job that keeps a Render **registry credential** for AWS ECR valid. It needs no long-lived AWS keys.

Every 3 hours it:

1. Authenticates to AWS through [Render's managed OIDC](https://render.com/docs/oidc). boto3 reads `AWS_ROLE_ARN` and the Render-provided `AWS_WEB_IDENTITY_TOKEN_FILE`.
2. Calls `ecr:GetAuthorizationToken`. The token lasts 12 hours.
3. Updates the Render registry credential through `PATCH /v1/registrycredentials/{id}`. If no credential with that name exists yet, it creates one.

## Why this design

Render's OIDC doesn't cover image pulls: per the [OIDC docs](https://render.com/docs/oidc#limitations), "OIDC auth does not currently enable image-backed services to pull private images from AWS ECR." So a registry credential has to be refreshed more often than every 12 hours.

**Why a cron job and not cron plus a workflow:** Workflows have [no native scheduling](https://render.com/docs/workflows), so you'd need a cron job to trigger them anyway. The work is three API calls that finish in a few seconds. A workflow would add a second service, the Render SDK and another failure point, and wouldn't add any durability. The cron job alone gets its durability from:

- **A 3-hour schedule against a 12-hour token.** Up to three runs in a row can fail and the token is still valid, so an outage of a few hours at AWS or Render fixes itself on the next good run. Runs take under a minute, so the extra runs cost almost nothing.
- **Retries inside each run.** boto3 uses its standard retry mode, and Render API calls retry on 429 and 5xx with backoff.
- **A non-zero exit on failure.** Render marks the run failed, so failure notifications fire.
- **At most one active run at a time.** Render guarantees this for cron jobs.
- **Idempotent runs.** The credential is found by name, then created or patched. Re-running is always safe.

## Setup

Requires a **Pro** workspace or higher, which OIDC needs.

1. **AWS OIDC provider.** In IAM, add an OpenID Connect provider:
   - URL: `https://oidc.render.com/<WORKSPACE_ID>`
   - Audience: `sts.amazonaws.com`
2. **Deploy the Blueprint** (`render.yaml`) and fill in the env vars marked `sync: false`. The first run will fail until steps 3 and 4 are done.
3. **IAM role.** Create a role using [`aws/trust-policy.json`](aws/trust-policy.json) and [`aws/permissions-policy.json`](aws/permissions-policy.json).
   - Scope the `sub` condition to the cron job's service ID. Cron job IDs start with `crn-`, not `srv-`; copy the ID from the dashboard. Render's subject format is `workspace:<WORKSPACE_ID>:environment:<ENVIRONMENT_ID or default>:service:<SERVICE_ID>` ([OIDC docs](https://render.com/docs/oidc)). The policy uses `environment:*` so it works whether or not the job is in an environment.
   - The pull permissions in the policy aren't used by this job. They're there because the ECR token inherits the caller's permissions, and Render needs those permissions to pull with the token.
4. **Set the env vars**, then redeploy so Render injects `AWS_WEB_IDENTITY_TOKEN_FILE`:

   | Var | Value |
   |---|---|
   | `AWS_ROLE_ARN` | ARN of the role from step 3 |
   | `AWS_REGION` | ECR region, e.g. `us-east-1` |
   | `RENDER_API_KEY` | A scoped Render API key for this workspace with **Workspaces: Read & write** (this covers registry credentials) |
   | `RENDER_WORKSPACE_ID` | `tea-...` (owner of the credential) |
   | `REGISTRY_CREDENTIAL_NAME` | Defaults to `aws-ecr` |
   | `REGISTRY_CREDENTIAL_ID` | Optional. Patch this ID directly and skip the lookup |

5. **Trigger a run** from the dashboard. Then point your image-backed services at the `aws-ecr` credential. The image URL is `<account>.dkr.ecr.<region>.amazonaws.com/<repo>:<tag>`.

## Notes

- The token belongs to one region. To pull from several regions, run one cron job per region, each with its own credential name.
- `RENDER_API_KEY` is the only long-lived secret, and Render's API has no OIDC equivalent. Store it only in this service's env. Use a scoped key, not a classic one: a classic key carries your full member role in every workspace you belong to. Scoped keys don't expire, so rotate this one yourself.
- Services that use the credential don't need a redeploy after a refresh. The API reference says services "must be redeployed to use updated values", but testing showed Render reads the credential's current value every time it pulls:
  - **Creating a deploy:** Render looks up the image with the current credential. With a bad token, the API rejects the deploy with a 400 (`could not be fetched`).
  - **Deploying:** a deploy right after a refresh pulled a new tag with the new token. The service was never redeployed to pick it up.
  - **Restarting:** a restart pulls the image again. With a bad token it failed with `image_pull_failed`, and the old instance kept serving. After a refresh, the next restart succeeded.

- **If the credential goes stale**, instances that are already running keep serving. But deploys, restarts and probably instance replacements fail until a refresh succeeds. Turn on failure notifications for the cron job. After the first failed run, you have about 9 hours to fix it before the last good token expires.
