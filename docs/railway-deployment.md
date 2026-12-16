# Deploy and roll back the public demo on Railway Free

Use a dedicated Railway Free project with one `waypoint-demo` service and one
500 MB volume. The app uses live DeepSeek chat and Duffel sandbox fares.
Free hosting may sleep between visits or pause when the monthly Railway
credits run out. DeepSeek bills separately for usage. Some Railway trial
accounts restrict outbound traffic, so check both providers before sharing
the link. [Railway Free plan](https://docs.railway.com/pricing/free-plan) ·
[DeepSeek pricing](https://api-docs.deepseek.com/quick_start/pricing/)

## First release

1. Once the release is on `main`, create a dedicated Railway project on
   Free and grant the Railway GitHub App access to `yunyiwinnieshe/NBTravelAI`.
   In that project create an empty service named `waypoint-demo`. Add
   `DEEPSEEK_API_KEY` and `DUFFEL_ACCESS_TOKEN` in the service's Variables tab.
   Use a Duffel sandbox token and seal both values. The repository config
   leaves those two variables to the dashboard. [Railway variables](https://docs.railway.com/variables#sealed-variables)
   Review and apply the staged changes in the dashboard before running
   `railway config plan` or `railway config apply`. To apply them without
   starting a deployment, hold **Alt** while clicking **Deploy**.
   [Railway staged changes](https://docs.railway.com/deployments/staged-changes)
2. From the repo root, install the Railway CLI and the TypeScript SDK
   locally. Sign in, link the dedicated project and environment, then preview
   the plan:

   ```sh
   npm install --no-save --package-lock=false railway
   railway login
   railway link
   railway config plan
   ```

   Check that the plan uses the root Dockerfile, one service, one volume at
   `/data`, port 8000, and the `/health` startup probe. Review the plan
   for resource deletions and confirm it targets the correct project before
   running `railway config apply`. [Railway CLI and infrastructure configuration](https://docs.railway.com/infrastructure-as-code)
3. In **Settings → Networking → Public Networking**, choose **Generate
   Domain** and use target port **8000**. Railway serves HTTPS for the
   generated domain. Use that domain for the checks below.
   [Railway public networking](https://docs.railway.com/networking/public-networking)

## Limits and storage

At startup the container gives its app user write access to the mounted
directory and drops root privileges before running Uvicorn. The same volume
holds planning sessions, resolved origins, and daily provider counters.
Keep one replica and the dashboard disabled.

- Each client IP gets 12 matched planning or recommendation writes per
  minute. Visitors behind the same IP share that allowance. Unmatched
  routes, health, and static pages do not use it.
- The shared limits are 250 Duffel sandbox calls and an estimated USD 10
  in DeepSeek usage per UTC day. The app reserves USD 0.31 per DeepSeek
  Flash attempt based on a full uncached context and the app's output
  limit, allowing 32 attempts at the default budget. Check the account's
  own billing limits and current prices before raising the cap.
  [DeepSeek pricing](https://api-docs.deepseek.com/quick_start/pricing/)
- Provider calls count toward the daily limits before they are sent, even
  if they fail or are retried. Exceeding a limit returns HTTP 429 with a
  `Retry-After` header.

Use `DEMO_TRUST_RAILWAY_EDGE=1` only on this dedicated demo service with
Railway public HTTPS ingress. The public edge sets `X-Real-IP` and replaces
any value supplied by the browser. Do not add a TCP proxy or allow untrusted
services in the same Railway environment, since private traffic bypasses
the edge. [Railway edge header behavior](https://station.railway.com/questions/security-clarification-x-real-ip-and-x-115c7e09)

## Verify the deployed release

1. Check that Railway marks the deployment **Active** and that its commit
   matches the intended release. Request `https://<domain>/health` and
   expect HTTP 200. Request `/observability/dashboard` on the same host and
   expect HTTP 404. Railway's startup probe checks the app without using
   provider credits. [Railway healthchecks](https://docs.railway.com/deployments/healthchecks)
   Before sharing the URL, verify that two separate client networks have
   independent write allowances and that the public edge replaces any
   client-supplied `X-Real-IP`. Session creation with an empty request body
   (JSON `{}`) can check the limiter without calling either provider.
2. Open `/demo/` in a clean browser. Submit a synthetic chat trip, verify the
   extracted details, then confirm. Check the results or no-match guidance
   and the sandbox fare label. A health response alone cannot verify the
   provider keys or outbound access.
3. For the persistence check, save the `session_id` from the browser's
   confirmation response. Redeploy the same release with the volume
   attached. Repeat `POST /trip-sessions/<session_id>/messages` with
   `{"action":"confirm"}` and check that it returns the same saved result.
   This confirms persistence without relying on the browser keeping the ID
   after refresh. Record the deployed commit and the smoke-test result.

## Roll back

The first release has no previous image to roll back to. Keep its public
URL unshared until the checks above pass.

1. Keep the same service and volume. In **Deployments**, find the last known
   good release and select **Rollback**. Railway restores that image and
   its variables. Check that the restored configuration still has the
   current secrets, dashboard setting, and budget limits before sharing
   the demo again. On Free, a removed image is normally retained for
   24 hours. After that, select **Redeploy** on the known-good deployment to
   rebuild from its original source. [Railway rollback](https://docs.railway.com/deployments/deployment-actions) ·
   [Image retention](https://docs.railway.com/pricing/plans#image-retention-policy)
2. If the older app cannot read the current SQLite schema, restore a
   compatible backup before resuming traffic. Back up before deploying
   schema changes. An image rollback keeps the data volume as it is. If you
   restore older usage counters, account for calls made since the backup
   before re-enabling provider traffic. [SQLite backup guidance](deepseek-planning-sessions.md#operational-limits)
3. Repeat the health, dashboard, browser, and saved-session checks.
