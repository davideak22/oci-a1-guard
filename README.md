# OCI A1 Guard

One approved attempt at a time for a single Frankfurt ARM VM. This is independent software. Oracle has not certified its schedule or guaranteed availability. The only infrastructure write in the worker is the official Python SDK's `LaunchInstance`. A successful call necessarily creates a boot volume and primary VNIC with an ephemeral public IPv4. There are no calls to upgrade, stop, resize, destroy, build a VCN, allocate extra disks or keep idle machines busy.

## Before you install

* Use one regular Linux user on one AMD64 host with systemd user services, a working login session, a synchronized clock, glibc 2.34 or newer and CPython 3.10–3.14 with venv and pip. Ubuntu 22.04 and 24.04 are suitable targets. Check for curl, sha256sum, ssh-keygen and loginctl. If missing on Ubuntu, the relevant packages are `curl ca-certificates coreutils openssh-client python3-venv dbus-user-session`. Allow disk space for the OCI SDK and installation cache. Connect over SSH as the intended user, without sudo on the installer.
* Have your tenancy, target compartment, regional public subnet and platform image OCIDs ready. The root compartment is supported. A dedicated launch compartment reduces IAM exposure. Check the [Frankfurt image ID in Oracle's image catalog](https://docs.oracle.com/en-us/iaas/images/ubuntu-2404/) against the Console's Always Free eligibility label for Canonical Ubuntu 24.04 Minimal aarch64. The approved image stays pinned. Supply the path to **one** existing OpenSSH `.pub` file. Keep its private counterpart on your client.
* Check the existing subnet's security lists, effective route and SSH source restrictions yourself. The script validates VCN, regional subnet, default internet gateway route and public IP support. It leaves all rules intact and cannot guarantee inbound SSH connectivity.
* Confirm your account-specific terms, no other A1 use this calendar month including recently terminated VMs, no trial, no paid plan, no concurrent resource changes and complete inventory access. Keep those conditions true for the whole run. Stop before changing any of them. Do not approve if uncertain.

## Authentication and authorization

Set up IAM separately in the Console. The installer cannot grant permissions. Prefer [instance principal authentication](https://docs.oracle.com/en-us/iaas/Content/Identity/Tasks/callingservicesfrominstances.htm) with a dynamic group matching only `instance.id = '<AMD-instance-OCID>'`. Leave the API profile prompt empty. All processes that can use this host's instance principal could exercise the grant. Use this method only on a trusted host.

For a dedicated API user instead, follow [Oracle's signing key instructions](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm). Register only the public key for that restricted user. Use a separate signing key from SSH. Store the private PEM locally in a private directory, accessible solely to the worker user. Unattended API signing here requires a file key without an interactive passphrase. Use an owned 0700 directory and 0600 files. The absolute config path must point to a dedicated file of this form. Never paste the private key, password or token into the installer.

```ini
[DEFAULT]
user=<dedicated-user-OCID>
tenancy=<tenancy-OCID>
fingerprint=<API-public-key-fingerprint>
key_file=/absolute/private/path/signing.pem
region=eu-frankfurt-1
```

Use a dedicated dynamic group or user group. Scope permissions to this region and the individual compartments where applicable. These are starting points for an administrator to validate against the current [Core Services permission table](https://docs.oracle.com/en-us/iaas/Content/Identity/Reference/corepolicyreference.htm), [service limits policies](https://docs.oracle.com/en-us/iaas/Content/General/service-limits/overview.htm) and [usage policies](https://docs.oracle.com/en-us/iaas/Content/Billing/Concepts/costanalysisoverview.htm).

| Purpose | Required scope |
|---|---|
| Inventory | Discover region subscriptions, ADs and the full compartment tree. ListInstances needs INSTANCE_READ. ListVolumes and ListBootVolumes need VOLUME_INSPECT. The inventory spans the tenancy. |
| Financial checks | Inspect limits, read resource-availability and usage-report in the tenancy. The default verification method also requires the [OSP subscription service](https://docs.oracle.com/en-us/iaas/tools/python/latest/api/osp_gateway/client/oci.osp_gateway.SubscriptionServiceClient.html) to allow ListSubscriptions. The two-Micro resource workflow instead requires ListShapes and manual Console confirmation. |
| Launch and progress | Get the platform image and shape compatibility, list work requests, read the created instance and its VNIC attachments and VNIC. Read the selected VCN, subnet, route table and internet gateway in their owning compartments. |
| Writes | Grant only INSTANCE_CREATE, INSTANCE_IMAGE_READ, VNIC_CREATE, VNIC_ATTACH and SUBNET_ATTACH for the launch operation, scoped to the destination and network as appropriate. |

### If ListShapes returns 404

The worker checks the region, ADs, image and image compatibility before ListShapes. A [404](https://docs.oracle.com/en-us/iaas/Content/API/References/apierrors.htm) can indicate an inaccessible or missing resource. A successful Cloud Shell query only verifies the signed-in user's access for that query. The VPS uses its configured identity and filters by launch compartment, AD, image and shape.

If you left the API profile blank, check the [dynamic group](https://docs.oracle.com/en-us/iaas/Content/Identity/dynamicgroups/To_create_a_dynamic_group.htm) for the single instance running the worker. Use that VM's instance OCID in the matching rule. In the following examples replace `Default` and `A1Worker` with the actual domain and dynamic group names. If using a dedicated API user, apply policy to its regular group instead. Check for an existing grant before adding anything.

For a root-compartment launch, this example grants only ListShapes in Frankfurt. For a child destination, replace `in tenancy` with `in compartment Launch` using the actual destination name. See Oracle's [policy variables](https://docs.oracle.com/en-us/iaas/Content/Identity/policyreference/policyreference_topic-General_Variables_for_All_Requests.htm).

```text
Allow dynamic-group 'Default'/'A1Worker' to inspect instances in tenancy where all {request.operation = 'ListShapes', request.region = 'FRA'}
```

After IAM propagation, run `~/.local/bin/a1-guard check-resources` once. If ListShapes still fails, verify the identity, target compartment and filtered query before making more changes. Do not remove the billing check.

The later ListInstances inventory check requires a separate permission. Listing instances exposes instance metadata across the selected scope. Only use this example on a trusted host where that visibility is appropriate.

```text
Allow dynamic-group 'Default'/'A1Worker' to read instances in tenancy where all {request.operation = 'ListInstances', request.region = 'FRA'}
```

### Launch permissions

Example write-side policy fragments for a dynamic group named A1Worker, with placeholder compartment names. Apply additional supported conditions for the actual subnet and shape where possible. These fragments assume separate read permissions above.

```text
Allow dynamic-group A1Worker to manage instances in compartment Launch where all {request.permission = 'INSTANCE_CREATE', request.region = 'FRA'}
Allow dynamic-group A1Worker to manage vnics in compartment Launch where all {request.permission = 'VNIC_CREATE', request.region = 'FRA'}
Allow dynamic-group A1Worker to manage vnics in compartment Launch where all {request.permission = 'VNIC_ATTACH', request.region = 'FRA'}
Allow dynamic-group A1Worker to use subnets in compartment Network where all {request.permission = 'SUBNET_ATTACH', request.region = 'FRA'}
```

Avoid administrator, payment, upgrade, delete, update or general network management grants. OCI tenancy-specific permissions and read visibility can prevent this workflow. A dry run checks reads. Write authorization is only evaluated on an approved launch. Revoke the grant or dedicated API key when finished.

## Install and operate

Use the verified one-line installer supplied with the commit. It downloads an uncompressed Python zip application into a private temporary directory and checks its SHA-256 before execution. You can also obtain the files at a trusted commit, check `sha256sum -c SHA256SUMS`, then run `python3 -I installer.pyz`. A checksum downloaded from the same untrusted source alone does not establish authenticity. The isolated virtual environment uses hash-locked binary wheels from PyPI, including OCI SDK 2.195.1.

Setup performs read-only checks and shows the proposal. Press Enter to stay paused. Only typing `APPROVE` authorizes scheduling. If lingering is off, the installer then uses sudo only for `loginctl enable-linger` for this user, so their user manager can run after logout and reboot. This affects the user's other systemd services too. The script never asks for an Oracle password.

```sh
~/.local/bin/a1-guard setup       # repeat initial setup before any launch attempt
~/.local/bin/a1-guard dry-run     # inspect eligibility without a launch
~/.local/bin/a1-guard status
tail -n 80 ~/.local/state/oci-a1-guard/events.log
systemctl --user status oci-a1-guard.timer
~/.local/bin/a1-guard stop
~/.local/bin/a1-guard resume      # recheck and explicitly approve a new seven-day window
~/.local/bin/a1-guard reconcile   # read-only lookup of a submitted job
~/.local/bin/a1-guard uninstall
```

Stop sets a durable flag and disables the timer. A call already sent cannot be canceled. If busy, check status after it finishes. A failed manual check can pause an active schedule. Uninstall removes program, environment and units, keeping private state, logs and any existing API key. It leaves user lingering unchanged to avoid disturbing unrelated services. Review lingering separately if this was the only use. No cloud resources are removed.

## Resource checks for two existing AMD Micros

Use this optional, separately approved workflow only if you can verify an unupgraded, post-trial Always Free account in the [Oracle Console](https://docs.oracle.com/en-us/iaas/Content/GSG/Concepts/console_topic-AccountCenter-Billing.htm). These checks are designed for a tenancy with exactly two stable AMD Micro instances. Oracle documents the A1 monthly allowance for all tenancies on its [Always Free page](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm). AMD instances have a separate allowance. Their disks count toward the same 200 GB storage limit.

1. For a paused installation of the original release with zero submissions, run the verified zip using `python3 -I installer.pyz --update-check`. This replaces only the recognized worker, retains setup, and runs a read-only check. It requires the existing pinned dependencies. If the check fails after the update, keep the state and use `~/.local/bin/a1-guard check-resources` after resolving the reported issue. For fresh installs, the default setup saves your inputs before the OSP check. Leave the schedule off.
2. Check the Console as the account owner. Confirm the plan, trial end, remaining usage, current terms and image eligibility. An Upgrade button by itself cannot establish the plan. Stop for any paid plan, active promotion, restriction, account change or uncertainty. Do not grant the VPS privileges to administer billing.
3. After a successful dry run, `~/.local/bin/a1-guard approve-resources` repeats the checks and displays the full proposal. It requires two separate acknowledgments, `ALWAYS FREE` for account status and `APPROVE` for the schedule. Press Enter to decline. Use the same command to renew after expiry. The ordinary `resume` command uses OSP.

This mode relies on your Console confirmation for plan status throughout the approved window. It cannot detect a plan upgrade directly. Stop before any account or resource changes. The worker never switches methods in response to an API error. In either mode, failed authorization stops the run. A 404 on OSP alone cannot identify your plan.

Every resource-mode preflight uses [ListShapes](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/compute/shape/list.html) for the selected AD, compartment and image, requiring the [LIMITED_FREE classification](https://docs.oracle.com/en-us/iaas/tools/python/latest/api/core/models/oci.core.models.Shape.html). It checks that both existing Micros are visible, at least one is 31 days old, their IDs match the approved pair, and at least two boot disks are visible. It still requires a usable tenancy-wide monthly usage report with no Ampere SKU, zero A1 usage in the live limit counters, sufficient quota and matching boot plus block volume totals. Neither the billing label nor instance age proves eligibility on its own. If the usage report is empty or inaccessible, scheduling is blocked. Do not grant broad privileges or remove these checks to get past an error.

## Safety model

* One systemd calendar timer wakes each minute. A missing active marker skips the service. When active, the worker checks the local deadline and next due time before importing OCI. It exits between calls. A lock serializes setup and checks. The first attempt has 0–120 seconds of jitter. Capacity rejections wait 900–1,020 seconds plus scheduling delay. Sorted discovery rotates through the three ADs. Oracle picks the fault domain.
* Each attempt checks for a single Frankfurt home subscription, plan evidence as described above (by default an OSP FREE_TIER plan at least 31 days old without upgrade evidence), an eligible platform image, the network, current-month usage by SKU, all compartments' VM and disk inventories, pending target work and effective Limits API counters for the tenancy and target. Missing or inconsistent evidence, even an empty usage report near month start, blocks provisioning. The operator must also confirm the promotion has ended. Usage data can lag. Service limits alone cannot establish entitlement.
* Oracle's [Always Free page](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm) gives 1,500 OCPU-hours and 9,000 GB-hours monthly. A 31-day month needs 1,488 and 8,928 for 2 OCPUs and 12 GB. Use these lower ceilings even where older material gives larger figures. Reserve 50 GB against the combined 200 GB boot and block allowance, even for a 47 GB image. Size and performance overrides are omitted. No backups are requested. Confirm current allowances anew on every approval. No atomic free-only launch guarantee exists in these checks.
* The only capacity retry is a known HTTP 500 capacity code with the specific out-of-host-capacity message. HTTP 429 TooManyRequests backs off 30, 60 and 120 minutes plus jitter, honoring longer Retry-After seconds or HTTP dates. The third throttle within an approval stops the job. Unexpected errors, including access, quota and billing failures, stop automated launches. Repeated polls never extend approval. A system clock rollback past the last state write pauses execution.
* The unique display name and tag persist with a fresh retry token written and synced before every distinct POST. Tokens never appear in status or logs. A crash during checks requires review. A timeout, malformed success or interrupted submission triggers read-only reconciliation by name, tag and pending work. A missing match is inconclusive. An uncertain submission stays sealed even if the token expires. Inspect Audit, work requests, instances and unattached disks in the Console. Never remove state or run a second copy to bypass a hold.
* After acceptance only read-only verification remains. Check status for the public IP. If approval expires or a read fails, use reconcile. A successful job never rearms, even on reinstall. The timer may remain enabled with its condition false. Local logs rotate at 256 KiB with four backups. Keep the state directory private and intact. Locks cannot protect against another host, a restored snapshot, a different user or a compromised account.
* Provisioning may fail permanently. No capacity reservation, benchmark, artificial load or idle-policy workaround is used. Oracle can reclaim idle instances or restrict accounts. Review [Oracle contracts for your country](https://www.oracle.com/contracts/cloud-services/), [Free Tier conditions](https://www.oracle.com/cloud/free/), [throttling and retry tokens](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/usingapi.htm), [SDK retries](https://docs.oracle.com/en-us/iaas/tools/python/latest/sdk_behaviors/retries.html), [capacity errors](https://docs.oracle.com/en-us/iaas/Content/Compute/Tasks/troubleshooting-out-of-host-capacity.htm) and [in-transit encryption](https://docs.oracle.com/en-us/iaas/Content/Compute/Tasks/enable-intransit-encryption.htm). No particular polling frequency is guaranteed safe. Stop if your agreement restricts automation.

## Offline verification

With the locked SDK installed in a virtual environment, run `python -m unittest -v`. Tests mock cloud responses and transport. Build reproducibly with `python3 build.py` and compare the resulting checksum to the independently pinned digest. No live tenancy, service permissions, image availability, prices or launch have been tested.
