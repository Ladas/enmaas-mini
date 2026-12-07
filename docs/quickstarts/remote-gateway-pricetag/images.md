# Application images

The installer consumes digest-pinned images and checks their runtime contracts.
Use source mode to rebuild the reviewed metering revision or to test another
branch/commit. Praxis, MaaS and PostgreSQL remain pinned published images in
either mode; only the PriceTag metering image has a source-build mode.

| Mode | MaaS and PriceTag |
| --- | --- |
| `--image-mode published` (default) | Pull the pinned MaaS and PriceTag demo images. No application source checkout. |
| `--image-mode source` | Build the reviewed PriceTag source (`20fa704`) on RHEL; MaaS is still the published Go `maas-api` image. `--metering-branch` requires a verified head. |

The installer checks image source labels and CPU architecture. MaaS is the
published `quay.io/redhat-et/enmaas-api` image from the public
[maas-api repository](https://github.com/redhat-et/maas-api). It is never built
from source by the installer. The EnMaaS profile runs without Kubernetes;
its embedded migrations run before the API serves requests. See the
[runtime and release qualification](../../development/maas-api.md).

## Open the installation session

For a **fresh host**, run from the workstation installation shell:

```console
ssh -t "${SSH_OPTS[@]}" "$RHEL_HOST" \
  'cd ~/secure-single-server && exec bash'
```

Run examples below in **this SSH session**. New shell? Restore
[connection settings](README.md#1-set-the-connection) first.

## Published images

Publication repositories:

```text
quay.io/redhat-et/praxis-ai
quay.io/redhat-et/enmaas-api
quay.io/redhat-et/pricetag-metering
```

The published images target `linux/amd64`. They are pinned in
`scripts/pricetag/install.py`; no moving `latest` tag is used. Override them only
to test another publication.

<details markdown="1">
<summary>Override published MaaS and PriceTag images</summary>

```console
cd ~/secure-single-server
read -r -p 'Gateway IP or DNS: ' GATEWAY_HOST
read -r -p 'MaaS repository@sha256:digest: ' MAAS_IMAGE
read -r -p 'PriceTag repository@sha256:digest: ' METERING_IMAGE
sudo scripts/pricetag/install --hostname "$GATEWAY_HOST" \
  --image-mode published --maas-image "$MAAS_IMAGE" --metering-image "$METERING_IMAGE"
```

Provider selection and hidden credential prompts follow. For unattended
configuration, combine these options with the [private credential-file
options](providers.md). Never put provider keys in command-line arguments.

</details>

<details markdown="1">
<summary>Build the reviewed metering source</summary>

Source mode defaults to the reviewed
`20fa70499a0b02e49d0d54abae99854c77760e7c` commit, the same revision as the
published image. It includes the standalone administration and
**My usage → API keys** (`/account?tab=keys`) candidate. The commit is recorded
in the image label and checked on import.

This revision supports `MAAS_API_CA_FILE` and rejects unverified private HTTP
MaaS validation, so source builds require `--maas-tls-bundle`. For a disposable
test host, create a private bundle with
`scripts/remote-gateway/credentials lab-tls` as shown in the quickstart. See
[private MaaS HTTPS](manual.md#private-maas-https).

```console
cd ~/secure-single-server
read -r -p 'Gateway IP or DNS: ' GATEWAY_HOST
sudo scripts/pricetag/install --hostname "$GATEWAY_HOST" \
  --image-mode source --maas-tls-bundle /root/maas-tls
```

</details>

<details markdown="1">
<summary>Build another metering branch or commit</summary>

For branches, add `--metering-branch BRANCH` to source mode. For pinned commits,
use the block below. Source: [PriceTag metering](https://github.com/redhat-et/pricetag-metering).

```console
cd ~/secure-single-server
read -r -p 'Gateway IP or DNS: ' GATEWAY_HOST
read -r -p 'PriceTag source commit: ' METERING_REVISION
sudo scripts/pricetag/install --hostname "$GATEWAY_HOST" \
  --image-mode source --metering-revision "$METERING_REVISION"
```

Use a branch **or** a full SHA, never both. A branch resolves to a printed
commit before building. Branch heads are not verified for the private MaaS
HTTPS contract (`MAAS_API_CA_FILE`), so `--metering-branch` is accepted only
when its head is on the installer's verified list. To use a different revision,
pin it with `--metering-revision`; use a verified revision when private MaaS
HTTPS is required. PriceTag schema/API changes need compatibility testing.

</details>

<details markdown="1">
<summary>Image verification and upgrade limits</summary>

Revision options also set expected source labels for published images. A mismatch
stops installation. Labels are provenance metadata, not signatures; use trusted
digests. These commands install fresh hosts, not upgrades or database migrations.

</details>
