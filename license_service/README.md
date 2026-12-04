# Internal license service

Use a dedicated `aispace-license` service account, `/opt/aispace-license` for code/venv and `/var/lib/aispace-license` mode 0700 for persistent data. Install `requirements.txt` into that venv. Copy the included unit to `/etc/systemd/system/aispace-license.service`.

Initialize once (never overwrite signing.pem):
```sh
cd /opt/aispace-license
sudo -u aispace-license venv/bin/python -m license_service.cli init
sudo systemctl daemon-reload
sudo systemctl enable --now aispace-license
```
Copy **only public.pem** into the client's trusted public-key configuration. Never package signing.pem or licenses.sqlite3. Production must replace test keys and use HTTPS; HTTP internal testing does not provide confidentiality.

Local administration, from `/opt/aispace-license`:
```sh
sudo -u aispace-license venv/bin/python -m license_service.cli create --expires 2026-12-31T23:59:59Z
sudo -u aispace-license venv/bin/python -m license_service.cli status --id LICENSE_ID
sudo -u aispace-license venv/bin/python -m license_service.cli renew --id LICENSE_ID --expires 2027-01-31T23:59:59Z
sudo -u aispace-license venv/bin/python -m license_service.cli disable --id LICENSE_ID
sudo -u aispace-license venv/bin/python -m license_service.cli unbind --id LICENSE_ID
journalctl -u aispace-license -n 100 --no-pager
sudo systemctl stop aispace-license
```
Create prints the code once. Protect that terminal output. The public application exposes no admin HTTP routes; the separate local-only administrator service is documented below. Access logging is disabled by the unit; do not enable request-body logging in a proxy.

Unbind increments binding generation and removes the previous bearer credential. Same-device activation returns the existing credential. Disable immediately rejects subsequent checks. Existing signed runtime permission can last up to its original 30-minute/expiry deadline if offline. Renewal does not re-enable disabled licenses; issue a new code if needed.

Rollback: stop the unit, restore the previous code directory/version while retaining the protected persistent directory and restart. Existing license records are preserved by the compatible schema migration documented below. Before opening port 8088, limit its security-group/firewall source to test public IPs and preserve SSH. Confirm NTP and `/health` from the test machine.

## First installation commands (after SSH/preflight succeeds)
These commands have not been executed on the target server. Upload only the license_service source directory to a staging directory first.
```sh
cat /etc/os-release
sudo ss -lntp
sudo ufw status verbose
timedatectl status
sudo systemctl list-units --type=service --state=running --no-pager
# Stop if either target directory or service belongs to an existing installation.
sudo test ! -e /opt/aispace-license
sudo test ! -e /var/lib/aispace-license
sudo useradd --system --user-group --home-dir /var/lib/aispace-license --shell /usr/sbin/nologin aispace-license
sudo install -d -m 0755 /opt/aispace-license
sudo install -d -m 0700 -o aispace-license -g aispace-license /var/lib/aispace-license
sudo cp -R ~/aispace-license-stage/license_service /opt/aispace-license/
sudo python3 -m venv /opt/aispace-license/venv
sudo /opt/aispace-license/venv/bin/pip install -r /opt/aispace-license/license_service/requirements.txt
cd /opt/aispace-license
sudo -u aispace-license venv/bin/python -m license_service.cli init
sudo install -m 0644 license_service/aispace-license.service /etc/systemd/system/aispace-license.service
sudo systemctl daemon-reload
sudo systemctl enable --now aispace-license
curl --fail http://127.0.0.1:8088/health
sudo systemctl is-enabled aispace-license
sudo systemctl is-active aispace-license
```
If python3-venv is unavailable, install that OS package after inspecting the OS. Do not change firewall until its current rules and SSH path are confirmed. Permit TCP8088 only from tester public /32 addresses. Do not overwrite pre-existing directories or keys.

## Client platform identity and runtime checks
Windows keeps the existing MachineGuid digest unchanged. macOS uses IOPlatformUUID; Linux uses /etc/machine-id with /var/lib/dbus/machine-id as fallback. Only application-specific hashes are sent; failed reads never produce a shared default. Successful identity reads are cached for the process.
Elapsed clocks compare suspend-inclusive and awake time: Windows GetTickCount64/QueryUnbiasedInterruptTime, Linux CLOCK_BOOTTIME/CLOCK_MONOTONIC, macOS mach_continuous_time/mach_absolute_time. Calendar adjustments do not extend authorization.
Network validation is serialized separately from cached-state access. Async business checks after resume reject new operations and schedule revalidation without blocking the event loop; old pre-suspend responses cannot restore permission.
Validation: Windows/Linux native identity and clock smoke passed; macOS covered through injected API tests only, pending native hardware verification. Focused P1/P2 plus authorization/DM regressions: 61 passed.

## Local administrator web (v1)

The separate `aispace-license-admin.service` serves only `127.0.0.1:8089`.
The public application has no administrator routes. Both use the same Store and database.
Set or reset the single administrator password locally (hidden interactive prompts):

```sh
cd /opt/aispace-license
sudo -u aispace-license venv/bin/python -m license_service.cli admin-password
sudo systemctl restart aispace-license-admin
```

No default password exists. Passwords require at least 8 characters and use salted scrypt; password changes invalidate existing sessions. The single administrator signs in with only a password, without a username.
Sessions last eight hours, are memory-only, and expire on service restart. Mutation requests require a session CSRF token.
Creation request IDs persist without retaining plaintext codes. A repeated request is rejected with instructions to check the list; it never creates another license.

```powershell
ssh -i "PATH_TO_SSH_PRIVATE_KEY" -N -L 8089:127.0.0.1:8089 "SSH_USER@LICENSE_SSH_HOST"
```

Open http://127.0.0.1:8089 in the administrator browser while SSH remains connected.

```sh
sudo systemctl start aispace-license-admin
sudo systemctl stop aispace-license-admin
sudo journalctl -u aispace-license-admin -n 100 --no-pager
```

## Commercial deployment and rollback

Stage the reviewed commit in `/opt/aispace-license/releases/<full-commit-sha>` with its own `venv` and the dependencies from `license_service/requirements.txt`. Keep the current release directories and virtual environments available for rollback. Both units switch releases through `90-ai-video-release.conf` in their respective systemd drop-in directories. The public unit serves port 8088 and reads `/etc/aispace-license/ai-video.env`. The administrator unit binds to `127.0.0.1:8089`.

Before changing the drop-ins, run the following in a root shell. Set `data_dir` to the live `LICENSE_DATA` directory if it differs from the default. Record the printed backup path in the deployment record.

```sh
set -eu
umask 077
data_dir=/var/lib/aispace-license
install -d -m 0700 /var/backups/aispace-license
backup_dir=$(mktemp -d /var/backups/aispace-license/pre-commercial-XXXXXXXX)
for unit in aispace-license.service aispace-license-admin.service; do
  release_dir=$(systemctl show "$unit" --property=WorkingDirectory --value)
  test -d "$release_dir/license_service"
  printf '%s\n' "$release_dir" > "$backup_dir/$unit.directory"
  tar -C "$release_dir" -czf "$backup_dir/$unit-code.tar.gz" license_service
  drop_in="/etc/systemd/system/$unit.d/90-ai-video-release.conf"
  if [ -f "$drop_in" ]; then
    cp -p -- "$drop_in" "$backup_dir/$unit.conf"
  else
    touch "$backup_dir/$unit.absent"
  fi
done
python3 - "$data_dir/licenses.sqlite3" "$backup_dir/licenses.sqlite3" <<'PY'
from pathlib import Path
import sqlite3
import sys

source, destination = map(Path, sys.argv[1:])
with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as live:
    with sqlite3.connect(destination) as backup:
        live.backup(backup)
        if backup.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise SystemExit("SQLite backup failed quick_check")
PY
printf 'Backup saved at %s\n' "$backup_dir"
```

Set `WorkingDirectory` and `ExecStart` in each release drop-in to the staged release and its `venv`, preserving each unit's application, bind address and port. Run `systemctl daemon-reload` and restart both units. Verify their working directories, the local health checks below, and `/health` through the configured public HTTPS hostname. Verify administrator login over the SSH tunnel, then check an existing license, its linked customer balance and the three price tiers. The [AI video guide](../guide/ai-video-phase1.md) documents the pricing and operator workflow.

If cutover checks fail, roll back both units from the pre-deployment snapshot. Run the following in a root shell with the recorded `backup_dir`. Keep the live SQLite database, signing key and service environment in place so that activation, recharge and ledger writes made after cutover are retained.

```sh
set -eu
backup_dir=/var/backups/aispace-license/pre-commercial-REPLACE_WITH_RECORDED_SUFFIX
for unit in aispace-license.service aispace-license-admin.service; do
  release_dir=$(cat "$backup_dir/$unit.directory")
  test -d "$release_dir/license_service"
  if [ ! -f "$backup_dir/$unit.conf" ]; then
    test -f "$backup_dir/$unit.absent"
  fi
done
for unit in aispace-license.service aispace-license-admin.service; do
  drop_in_dir="/etc/systemd/system/$unit.d"
  drop_in="$drop_in_dir/90-ai-video-release.conf"
  if [ -f "$backup_dir/$unit.conf" ]; then
    install -d -m 0755 "$drop_in_dir"
    cp -p -- "$backup_dir/$unit.conf" "$drop_in"
  else
    rm -f -- "$drop_in"
  fi
done
systemctl daemon-reload
systemctl restart aispace-license.service aispace-license-admin.service
for unit in aispace-license.service aispace-license-admin.service; do
  test "$(systemctl show "$unit" --property=WorkingDirectory --value)" = "$(cat "$backup_dir/$unit.directory")"
done
curl -fsS --retry 5 --retry-connrefused --max-time 5 http://127.0.0.1:8088/health
curl -fsS --retry 5 --retry-connrefused --max-time 5 http://127.0.0.1:8089/ >/dev/null
```

After rollback, repeat the public HTTPS health check and administrator login check.

## Automatic release and admin v3

The worker stops creating an unconfirmed task 15 minutes after its first attempt.
Without an upstream ID or a live local request, it atomically terminates the task
and releases its original `task_id:settled` reservation. Historical uncertain tasks
are included, regardless of an old `next_poll` delay. Tasks with upstream IDs keep
querying their original upstream job. A release failure creates a pending exception;
the administrator can retry the same settlement after a fresh eligibility check.

Both services must run this version on the same host, with the same absolute SQLite
path and permission to open `<database>.video-worker.lock`. The OS lock covers the
outbound request and receipt transaction, across processes, and is released on
process exit. Do not delete the lock file while a service runs. It is not a timed
lease, so a slow live request cannot be mistaken for an abandoned request. This is
the existing single-host SQLite deployment model, not a distributed lock.

Schema initialization adds three job columns (`auto_released`, `exception_kind`,
`review_state`), `video_events` and `video_operations`. Existing tasks, customers,
authorization mappings and ledger identities are preserved. Stop both old services
before switching versions: older workers do not honor the new request lock. Use
the database backup and two-service cutover procedure above. Rollback must also
stop both workers first; do not restore an old database over new ledger writes or
resume the older worker on unresolved automatic-release exceptions.

Admin navigation is 客户余额 / 生成记录 / 异常核对. Records use server-side filters,
stable timestamp/ID ordering and bounded pages. The shared drawer exposes task,
delivery-report, ledger and reconciliation metadata; it does not expose prompts,
reference images or a video library. An exception's follow-up/closure does not
modify the ledger. Unresolved delivery exceptions cannot be closed by declaring
credits released. The shared drawer's explicit delivery-return action requires an
operator, evidence and confirmation of customer, original task, amount and billing
state. In one transaction it rechecks delivery eligibility, releases the original
hold or refunds the original consume settlement once (`:refund` reverses
`:settled`), then terminates the task and records the operation. Existing releases
and refunds never add credits again; changed state requires a fresh confirmation.
This is separate from retrying a failed automatic release. Request IDs and payload fingerprints make admin retries
idempotent; uncertain responses are checked against the original operation history.
Late receipts remain associated with the terminated task, create an exception,
and never restart generation or charge the customer. Duplicate late receipts do
not reopen a reconciled exception.

The 0.6.5 client already supports `unavailable`, displays the server error, restores
description/reference/final prompt, refreshes balances, and requires confirmation
of a new quote with a new request key and `retry_id`. No client source/version
change is required. The server retains the original inputs for this recovery.

Offline validation (temporary databases, mock provider, test credits only):

```powershell
.venv/Scripts/python.exe -m pytest tests/test_ai_video_auto_release.py tests/test_ai_video_managed.py tests/test_ai_video_recovery.py tests/test_ai_video.py tests/test_commercial_license.py tests/test_license_platform.py tests/test_license_qa_recovery.py -q -ra
.venv/Scripts/python.exe -m pytest tests/ai_video_admin_browser.py tests/ai_video_managed_browser.py -q -ra
npm run build:ui
```

Browser screenshots are written to `output/playwright/admin-v3/`. The browser
checks cover the three entries, normal read-only details, follow-up, closure,
request loss and original-operation reconciliation, eligibility changes,
release confirmation/success, an empty queue and load failures. Browser execution
requires the existing Patchright and Chrome test dependencies. Nginx integration
is skipped unless `AISPACE_TEST_NGINX` points to an executable. Production,
paid-provider behavior, Linux process locks and packaged desktop binaries must
be validated in their respective environments before a later authorized release.

## Nginx request limit for managed AI video

Add the [AI video jobs location](nginx-ai-video-jobs.conf.example) inside the existing HTTPS `server` block. Keep the existing license service routes and proxy policy in place. The exact-match location allows a 25 MiB request body for `/v1/ai-video/jobs`. The service caps the Base64 field at 25 MiB, and the full request must fit within the Nginx limit, including JSON fields. Other paths retain their existing limits. If the site sets access controls or proxy options in a sibling location, apply those same settings to the exact-match location. [Nginx request body limit reference](https://nginx.org/en/docs/http/ngx_http_core_module.html#client_max_body_size)

Validate the staged configuration with `nginx -t`. In an isolated environment, verify that a normalized desktop reference image reaches the service. Test an authenticated synthetic request at 25 MiB and verify that the same route returns 413 above 25 MiB. Verify that an unrelated path still returns 413 at its existing limit. The [AI video guide](../guide/ai-video-phase1.md) lists the acceptance commands. To roll back the proxy change, restore the previous configuration, run `nginx -t`, then reload Nginx.
