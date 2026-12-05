# Stardust cloud business service

In compatibility mode the workbench runs on Vercel. Its server calls `https://moblm.com/stardust-business/v1/…` over TLS. Nginx maps this prefix to the Spring Boot service at `127.0.0.1:18091/v1/…`. Only the host exposes `GET /health` on the loopback listener. The business location accepts JSON envelopes up to 16 MiB.

## Build and verify the release

Build the `cloud-business` module on JDK 21 targeting Java 17. From the repository root:

```sh
mvn -f cloud-business/pom.xml clean verify
python3 infra/cloud-business/package.py
```

The packager reads `cloud-business/target/cloud-business.jar` and writes `infra/cloud-business/dist/<manifest-sha256>/`. The default compatibility bundle includes the executable JAR, systemd unit, JVM launcher, journal configuration, Nginx location, bootstrap, read-only probes, release environment and checksums. Build the complete material worker image separately with `infra/material-worker/Dockerfile` from the same reviewed commit as the JVM release. A local build with uncommitted inputs has a `-dirty` source label.

Transfer the bundle to a fresh root-owned `/opt/stardust-cloud-business/releases/<manifest-sha256>/` directory. Give the service read/traverse access to release files and directories. Compare `sha256sum SHA256SUMS` with the build fingerprint and run `sha256sum -c SHA256SUMS`. Retain the previous release, unit, location and worker launch definition for rollback.

## Runtime credentials

| Consumer | Configuration |
|---|---|
| JVM | `SUPABASE_URL`, `SUPABASE_PUBLISHABLE_KEY`, `STARDUST_BUSINESS_SECRET` (primary), `STARDUST_BUSINESS_WORKER_SECRET` (worker), `STARDUST_JAVA_SUBMISSION_SECRET` (database admission and metering). systemd loads these into a private credential directory for the dynamic service user. |
| Vercel production | `STARDUST_BUSINESS_URL=https://moblm.com/stardust-business` and the primary `STARDUST_BUSINESS_SECRET`, stored as Sensitive on project `stardust-agent`. |
| Material worker | The supplemental `worker-client.env` sets the HTTPS base URL and maps the worker-scoped key to the client's `STARDUST_BUSINESS_SECRET`. The existing worker configuration supplies its `MATERIAL_WORKER_SECRET` bearer capability. |
| Database | Register the Java submission credential's SHA-256 digest with the Java admission capability. Preserve the existing Vercel capability during rollout and rollback. |

On first install, run `sudo python3 init-runtime.py` from the verified release. It reads the two Supabase settings by name from `/etc/stardust-material-worker/worker.env`, generates three independent random values, and atomically installs the files under `/etc/stardust-cloud-business/` with root-only permissions. Reuse an existing installation. The database operator reads only `/etc/stardust-cloud-business/submission.sha256`. Register that digest through the release's additive database migration and verify admission before enabling submissions.

Provision the Vercel primary via stdin in an authenticated production project session. For example, run this on the release workstation with `BUSINESS_HOST` set to the authorized SSH alias. It verifies the entire input before calling Vercel and keeps credential bytes out of shell arguments and terminal output.

```python
import os, re, subprocess

primary = subprocess.run(
    ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
     os.environ["BUSINESS_HOST"], "sudo -n cat /etc/stardust-cloud-business/runtime/STARDUST_BUSINESS_SECRET"],
    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
).stdout
if not re.fullmatch(b"[a-f0-9]{64}", primary):
    raise SystemExit("Primary credential unavailable")
subprocess.run(
    ["vercel", "env", "add", "STARDUST_BUSINESS_SECRET", "production",
     "--project", "stardust-agent", "--sensitive", "--non-interactive"],
    input=primary, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
)
```

Spring Boot submits and applies material tasks directly through Supabase. It also sends reserve, switch, settle and refund commands to `material_java_worker_meter` after verifying the inference relay’s signed decision. The Python switch endpoint remains available for older releases during the upgrade.

## Direct candidate

`package.py --mode direct` builds a separate `stardust-cloud-business-direct.service`. Both modes scan application classes, resources and nested libraries. The packager uses the build JDK’s `javap` to verify the runtime class annotation on each approved direct credential reader. The service unit fixes the Spring workbench mode on the JVM command line.

The candidate uses its own dynamic user, journal namespace and release pointer at `/opt/stardust-cloud-business-direct/current`. Its default listener is `127.0.0.1:18092`. The compatibility service continues on port 18091. Install the candidate’s journal configuration as `journald@stardust-cloud-business-direct.conf`. The candidate can start and undergo loopback acceptance before any ingress change.

The five existing files in `/etc/stardust-cloud-business/runtime/` suffice for basic startup. Each optional `--credential NAME` adds one systemd `LoadCredential` from `/etc/stardust-cloud-business/direct/NAME`. The build takes only names. Provision the selected root-private source files through the installation's credential manager, using the values registered for the corresponding database, provider or engine. A site-specific direct unit drop-in can also add these individual `LoadCredential` entries. The launcher checks the credential directory and supplies Spring with this config tree. The worker client overlay keeps its original worker-only transport key.

When the existing production credentials are sealed on Vercel, set `STARDUST_CREDENTIAL_BROKER=true` on the direct JVM and its private Vercel engine. The direct unit uses its five baseline credential files. Deploy the engine in the existing Vercel project and production environment with `STARDUST_ENGINE_ONLY=true` and a separate HTTPS alias. The JVM and document worker use that alias for `STARDUST_AI_ENGINE_URL`. The engine and worker address the JVM at `https://moblm.com/stardust-direct-service` with their respective service identities.

In this mode Spring AI selects the evidence and validates the model output. Vercel resolves the authenticated owner's saved DeepSeek configuration and sends the fixed material-question request to DeepSeek. For an accepted chapter Vercel seals the configuration to the owner, project, job and target. Its worker callback opens the snapshot after checking the lease. Billing, review and account operations use the original credentials only inside their fixed private handlers. The public workbench keeps its own domain during candidate acceptance. Check the capability flags and open an actual exported Word file before completing the cutover.

For a candidate using the service access token flow, the grants for preset models, provider cards and paired vouchers can be packaged together.

```sh
python3 infra/cloud-business/package.py --mode direct \
  --credential WORKBENCH_BACKEND_SECRET --credential WORKBENCH_REDEEM_ENCRYPTION_KEY \
  --credential WOPALLY_SERVICE_ACCESS_TOKEN --credential WOPALLY_WORKBENCH_API_KEY \
  --credential WOPALLY_WORKBENCH_API_KEY_ID
```

| Direct feature | Inputs selected by the operator |
|---|---|
| Preset models | Use the service access token or select both `WOPALLY_SERVICE_EMAIL` and `WOPALLY_SERVICE_PASSWORD` for login. Set the provider origins, model URL, key ID, service account ID and the current `WORKBENCH_MODEL_BUNDLE_READY/PAUSED` settings. The private engine advertises its preset capability independently. |
| Provider cards and paired vouchers | Use the scoped backend capability and the existing redemption encryption key. Carry forward the approved/paused flags for both card redemption and vouchers, the verified provider flag, allowed card values, shop URL, redeem/history paths and shop-link setting. The service uses the publishable database key and scoped backend RPCs for these features. |
| Materials and account-owned models | Select `MATERIAL_SUBMIT_SECRET` for material reads and `USER_CONFIG_ENCRYPTION_KEY` for the account model store shared with the engine. Carry forward the material pipeline, hardened, worker and platform readiness flags. Account-owned DeepSeek uses the authenticated user’s saved configuration. The launcher accepts the material QA provider, model and Ollama port settings. |
| Review and billing scheduling | Select `WORKBENCH_BACKEND_SECRET`, `REVIEW_WORKER_SECRET` and `REVIEW_CONFIGURE_SECRET` for review, or the backend capability and `BILLING_DIAGNOSTIC_TOKEN` for reconciliation. Supply the current readiness flags and `STARDUST_SCHEDULER_PUBLIC_ORIGIN`. Keep existing scheduled jobs pointed at the approved origin during candidate acceptance. |

Use `[Service]` / `Environment=NAME=value` entries in the **direct** unit drop-in for nonsecret settings. For example, `STARDUST_BUSINESS_PORT` selects the candidate port and `STARDUST_AI_ENGINE_URL` selects its private engine (default `http://127.0.0.1:8000`). The key ID can be supplied as a direct setting or a credential file. A selected file takes precedence. The launcher forwards the public options listed in `DIRECT_SETTINGS` in `start.py`. Running `package.py --help` lists the optional private grants. The service role key and the Python review provider’s standby key stay outside the JVM credential contract.

From the verified candidate directory, use `smoke.py host --port 18092` with the commit and secret-file options shown below. Check the candidate’s `/api/config` for `direct_spring`, `preset_enabled`, `card_redemption_enabled` and `voucher_redemption_enabled` against the intended settings. For local regression tests, build the module and run `python3 -m unittest discover -s infra/cloud-business -p test_release.py`. The real-JAR test uses loopback services and synthetic credentials.

## Install and cut over the compatibility service

1. Record the existing deployment IDs and release targets. Verify space for the candidate and retained rollback bundle, the host Java 17 executable in the unit, and availability of the loopback port. Recheck application baselines before the ingress change.
2. Set `release` to the absolute path of the verified bundle. Stage the release pointer and unit as root. These commands leave the unit inactive on a first installation.

   ```sh
   base=/opt/stardust-cloud-business
   ln -s "$release" "$base/current.next"
   mv -Tf "$base/current.next" "$base/current"
   install -m 0644 "$release/journald.conf" /etc/systemd/journald@stardust-cloud-business.conf
   install -m 0644 "$release/stardust-cloud-business.service" /etc/systemd/system/
   systemd-analyze verify /etc/systemd/system/stardust-cloud-business.service
   systemctl daemon-reload
   ```

3. Start `stardust-cloud-business.service` for loopback acceptance. The unit runs as an unprivileged dynamic user with a 512 MiB memory limit, one CPU quota, a 96-task limit and a volatile 8 MiB journal namespace. From the release directory run:

   ```sh
   sudo python3 smoke.py host --commit "$(cut -d= -f2 release.env)" \
     --secret-file /etc/stardust-cloud-business/runtime/STARDUST_BUSINESS_SECRET
   ```

   The probe verifies the running release, JSON 403 for absent or wrong service credentials, and 401 for the primary credential without a user session. It also sends an authenticated `POST /v1/auth/exchange` command to read the provider's public `GET /auth/v1/settings` through the configured Supabase TLS origin using its publishable key. It reports the result and elapsed time. Diagnostics are available with `journalctl --namespace=stardust-cloud-business -u stardust-cloud-business.service`.

4. Stage `nginx-location.conf` under `/etc/nginx/snippets/stardust-cloud-business.conf` and include it once inside the existing `moblm.com` **443** server. Verify the pending diff, run `nginx -t`, then gracefully reload Nginx. Run `smoke.py https` with the primary credential from a secure server-side environment. Validate the same public-settings command from the actual Vercel candidate function, plus an encoded 7 MB submission in staging. A browser-to-Vercel upload has its own body limit. [Vercel Function limits](https://vercel.com/docs/functions/limitations)
5. Prepare the Vercel candidate with its production settings. The registered-track release uses the database migrations through `20261205023700_direct_receipt_recovery.sql` and the edge relay routes for `/v1/accounts/meter/*`. Build the material worker image from the same candidate commit with `infra/material-worker/Dockerfile`, off the production host. Verify the immutable image ID before handover so generation, review, and Word rendering use the tested Python code. Add `--add-host moblm.com:host-gateway` and the supplemental root-only `--env-file /etc/stardust-cloud-business/worker-client.env`; preserve the existing launch options and worker environment. Include `moblm.com` in the proxy bypass list if an outbound proxy is used. Before enabling Java-only metering, drain running legacy tasks and verify the existing reconciliation route can read pending receipts. Keep the previous worker image available for rollback.
6. In the replacement worker, verify routing to the local Docker gateway and worker-only authorization. A scoped token receives 403 on `/v1/session` and 401 on `/v1/worker/heartbeat` without a material bearer. From the release directory:

   ```sh
   gateway=$(sudo docker inspect -f '{{(index .NetworkSettings.Networks "bridge").Gateway}}' "$worker")
   sudo docker exec -i "$worker" python - worker --gateway "$gateway" < smoke.py
   ```

7. Promote the tested Vercel deployment and verify a controlled job through admission, heartbeat and completion. Check retry idempotency, fallback billing and the previous site baselines. Enable the unit at boot with `systemctl enable stardust-cloud-business.service` after acceptance.

## Rollback

Restore the previous Vercel deployment and alias. Drain the candidate worker at a safe lease boundary and restore its previous image, mounts, launch settings and environment. For a JVM upgrade, atomically point `current` to the retained release, restore its unit/configuration, run `systemctl daemon-reload`, restart only `stardust-cloud-business.service` and rerun the probes. For a first-install rollback, remove the dedicated include, validate with `nginx -t`, gracefully reload Nginx and stop/disable the dedicated unit. Verify the workbench, worker heartbeat and site baselines. Revoke only the Java admission digest once in-flight Java work has drained.
