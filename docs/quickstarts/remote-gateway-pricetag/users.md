# Users, budgets and keys

Admin is always created; Alice/Bob are optional. Ordinary users inherit $5/month
unless configured otherwise. Keys expire within 90 days. Use ordinary-user keys
for inference: admin is quota-exempt.

**Administration → Users** manages identities and manager relationships;
**User quota** manages per-user USD overrides; **User keys** issues onboarding keys.
**My usage → API keys** manages personal keys. The commands below use service APIs.

## Open the management session

From the **workstation shell used for installation**:

```console
ssh -t "${SSH_OPTS[@]}" "$RHEL_HOST" \
  'cd ~/secure-single-server && exec bash'
```

Run operations below in **this SSH session**; `exit` returns to your workstation.
New shell? Restore [connection variables](README.md#1-set-the-connection) first.

## Create a user

```console
sudo python3 scripts/pricetag/user --subject carol --name Carol \
  --monthly-usd 5 --key-lifetime 30d --output /root/pricetag-admin/carol.key
sudo cat /root/pricetag-admin/carol.key
```

Omit `--monthly-usd` to inherit the default; omit `--key-lifetime` for 90 days.
On your workstation, follow [client setup](README.md#5-prepare-the-local-connection)
with `INFERENCE_USER=carol`. That key charges Carol's budget.

## Bulk load a roster

There is no single bulk-import endpoint. Automate the normal management API
sequence instead: upsert each identity, optionally set a budget, and issue each
key separately. The repository contains a synthetic 100-person example roster at
`docs/examples/pricetag/users-100.json`. It contains only non-real names,
subjects, and roles—never credentials.

From a workstation with the [administrator key and CA](README.md#5-prepare-the-local-connection),
create a private working directory and process the roster. This example issues
30-day keys and saves every response in a new private file:

```console
umask 077
BULK_DIR=$(mktemp -d)
ROSTER="$REPO/docs/examples/pricetag/users-100.json"

while IFS= read -r user; do
  subject=$(printf '%s' "$user" | jq -r .subject)
  printf '%s\n' "$user" >"$BULK_DIR/$subject.user-input.json"
  python3 "$REPO/scripts/pricetag/api" PUT /api/v1/management/users \
    --url "$GATEWAY_URL" --key-file "$CLIENT_DIR/admin.key" \
    --ca-file "$CLIENT_DIR/ca.pem" --input "$BULK_DIR/$subject.user-input.json" \
    --output "$BULK_DIR/$subject.user-result.json"

  printf '{"subject":"%s","monthly_usd":5}\n' "$subject" \
    >"$BULK_DIR/$subject.budget-input.json"
  python3 "$REPO/scripts/pricetag/api" PUT /api/v1/management/budgets \
    --url "$GATEWAY_URL" --key-file "$CLIENT_DIR/admin.key" \
    --ca-file "$CLIENT_DIR/ca.pem" --input "$BULK_DIR/$subject.budget-input.json" \
    --output "$BULK_DIR/$subject.budget-result.json"

  printf '{"subject":"%s","name":"bulk-onboarding","expiresIn":"30d"}\n' "$subject" \
    >"$BULK_DIR/$subject.key-input.json"
  python3 "$REPO/scripts/pricetag/api" POST /api/v1/management/keys \
    --url "$GATEWAY_URL" --key-file "$CLIENT_DIR/admin.key" \
    --ca-file "$CLIENT_DIR/ca.pem" --input "$BULK_DIR/$subject.key-input.json" \
    --output "$BULK_DIR/$subject.key-result.json"
done < <(jq -c '.[]' "$ROSTER")

printf 'Bulk results: %s\n' "$BULK_DIR"
```

The `*.key-result.json` files contain one-time credentials. Distribute each file
securely, then remove it from the administrator workstation when it is no longer
needed. A transport or output failure does not prove that key issuance failed;
inspect the server and saved response before retrying that person. For a
resumable import, record each completed subject and key ID in a private manifest
before advancing to the next person.

## Change a budget

```console
sudo python3 scripts/pricetag/user --subject carol --monthly-usd 10 --no-key
```

Existing keys and usage are preserved. Allow up to 15 seconds for cached
admission decisions to expire.

## List users and keys

The administrator dashboard's **Users** page lists local identities. To list
one user's keys and expiry/status metadata (not the key values):

```console
sudo python3 scripts/pricetag/maas-key list --subject carol
```

To read a saved key for login or secure copying:

```console
sudo cat /root/pricetag-admin/carol.key
```

## Manage keys in the dashboard

**Administration → Users** creates an identity without a key. Search by login or
name, filter all/active/inactive users, and use **Edit** to update the selected login.
The table defaults to five users per page. Select a row to inspect active keys
and confirm **Revoke all keys**.

**Administration → User keys → Issue onboarding key** adds a key; it does not replace existing keys. Choose **Copy key** or **Download .key**,
then **Dismiss key**. The secret is hidden by default and is not saved in browser storage.

Users open **API keys** on their account page (`/account?tab=keys`).
**Create key** opens the issuance dialog with a name and lifetime. Download the
key, confirm it has been saved, then close the dialog. The secret is hidden
unless **Show** is selected; copy/download does not require revealing it. Active keys appear first, with expiry
and remaining lifetime. **Revoke** stops a key; use the **Status** filter to view
Active, Revoked, Expired or All records. Permanent deletion is not supported. The deployed MaaS cleanup
API targets expired ephemeral keys, not ordinary revoked key records.

Administrators can **Check active keys** and **Revoke all keys** for the selected
user. These actions cover all linked logins. Revocation does not disable the user
or end an existing browser session; suspend the account to block both. A new key
can be created later. Do not share administrator keys with ordinary users.

Downloaded files contain only the credential. Keep the file private and use its
path in the [OpenCode setup](clients.md):

```sh
chmod 600 /path/to/pricetag.key
```

## Inspect a user's view

As superadmin, select the user in **Administration → User keys → Issue onboarding key**
and choose **View selected user’s usage** or **View selected user’s team**.
Confirm **Continue**; no key needs to be issued or copied. The personal page
identifies the target in its header. To leave that view, choose **Logout**,
confirm **Continue**, and sign in again with your administrator key. The
published personal page has no impersonation banner or return control. The
team page retains its **Viewing as** banner and **Return to administrator view**
action; confirm it to restore your administrator view.

Impersonation is read-only and follows the target's current identity/team scope.
It does not allow administrative changes or key issuance. To demonstrate the
user's actual login and key management, sign in with their key in a separate
browser profile. See the [demo walkthrough](demo.md#3-inspect-a-users-view-through-impersonation).

## Rotate or revoke a key

```console
sudo python3 scripts/pricetag/user --subject carol --rotate \
  --key-lifetime 30d --output /root/pricetag-admin/carol-next.key
```

Copy the new file to your workstation, then use its path as `KEY_FILE` and
restart OpenCode. Rotation saves the replacement before
revoking previous keys named `inference`; use a new output filename each time.
To revoke a specific key, copy its ID from `list`:

```console
sudo python3 scripts/pricetag/maas-key revoke --subject carol --key-id OLD_KEY_ID
```

<details markdown="1">
<summary>Copy a rotated key and switch OpenCode</summary>

Run in the **workstation installation shell**, after exiting SSH:

```console
umask 077
KEY_FILE="$CLIENT_DIR/carol-next.key"
ssh "${SSH_OPTS[@]}" "$RHEL_HOST" 'sudo cat /root/pricetag-admin/carol-next.key' > "$KEY_FILE"
chmod 600 "$KEY_FILE"
printf 'User key saved at: %s\n' "$KEY_FILE"
```

In your project shell, set `KEY_FILE` to that printed path and rerun the
[OpenCode command](README.md#6-run-opencode). For a saved native configuration,
regenerate it with this key path. Alternatively, securely replace the contents
of the key file it already references and restart OpenCode.

</details>

<details markdown="1">
<summary>Rotate with an overlap while clients switch</summary>

```console
sudo python3 scripts/pricetag/maas-key create --subject carol \
  --name laptop-next --expires-in 30d --output /root/pricetag-admin/carol-laptop.key
```

Switch the client, verify inference, then revoke the old key by ID.

</details>

<details markdown="1">
<summary>Find saved keys or recover access</summary>

```console
sudo find /root/pricetag-admin -maxdepth 1 -type f -name '*.key' -print
```

Saved files may contain revoked keys; `maas-key list` is authoritative. Use
`--admin` for key operations on the configured administrator identity.
An SSH administrator can issue a replacement after all a user's keys expire.
If rotation reports a revocation failure, retain the new file and revoke the
reported old IDs after checking their status.

</details>

<details markdown="1">
<summary>Dashboard versus CLI: supported operations</summary>

| Task | Available interface |
| --- | --- |
| View aggregate and user spending | Administrator dashboard |
| View local users and change administrator roles or manager relationships | Administrator **Users** |
| Set the default monthly allowance and post-limit model exceptions | Administrator **Safety Net** (`/api/v1/admin/safety-net`) |
| Create users or change an individual allowance | Administration → Users / User quota → Per-user monthly quota overrides; SSH `scripts/pricetag/user` uses the same PriceTag APIs |
| Issue onboarding keys | Administration → User keys → Issue onboarding key |
| Create/search/revoke your own keys | My usage → API keys (`/account?tab=keys`): search by name or ID, filter Active/Revoked/Expired/All, and select 5/20/50 rows per page; SSH `scripts/pricetag/maas-key` remains available |
| Configure providers, credentials and advertised models | SSH [provider helper](providers.md) |
| View personal/team spending | Usage is personal for users/managers; My team follows manager relationships |
| Inspect a user’s scoped view without their key | Superadmin View / Team links; read-only impersonation with confirmed return |

The default monthly allowance applies separately to each user. An individual
allowance overrides that default. This deployment starts with an empty
post-limit exception list, so no model bypasses the USD limit.

</details>

<details markdown="1">
<summary>Administration boundaries and upstream API gaps</summary>

- The matching PriceTag demo image is required.
  Published upstream images do not yet provide this complete contract.
- MaaS owns keys; PriceTag owns identities, usage and budgets. Public browser
  management is authenticated by PriceTag; MaaS lifecycle endpoints stay private.
- User and budget writes use PriceTag APIs; deployment scripts do not write
  business tables. See [pricing management](pricing.md) for price changes.
- Deactivation suspends sessions and inference through the gateway. It is not
  permanent key deletion. Reactivation can make unrevoked finite keys usable again.
- Key expiry/revocation stops inference but does not end an existing browser session;
  suspend the profile to deny both. Sessions have their own seven-day lifetime.
- The `super_admin` role bypasses quotas. Grant it only to administrators;
  ordinary inference users keep the `user` role.

</details>

## Limits

- Monthly admission decisions are cached for about 15 seconds; concurrent or
  delayed requests can overshoot a USD allowance.
- Key revocation stops new key validation, but does **not** end an existing
  dashboard session. It is not complete account offboarding.
- MaaS administration stays on host loopback over SSH. Host administrators and
  configured service peers are privileged.
- Raw-event retention, upgrades and backup/recovery are not qualified by this
  fresh-install guide. Use the [mock benchmark](../../testing/pricetag-perf.md)
  to measure resource and storage growth.

For automation over SSH, use the [private management API client](management-api.md).
