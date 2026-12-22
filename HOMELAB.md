# Personal Otari builds

Once this commit is on the fork's main branch, enable GitHub Actions on
[bergercookie/otari](https://github.com/bergercookie/otari/actions) if needed.
Choose **Publish homelab Otari**, then **Run workflow** on **main**. The CLI
equivalent is

```sh
gh workflow run homelab.yml --repo bergercookie/otari --ref main
```

The workflow uses GitHub's built-in token. It publishes Linux AMD64 and ARM64
images to GHCR and creates a [fork release](https://github.com/bergercookie/otari/releases)
with a unique image tag, checksums and two compressed Docker archives.
Release assets are public if the fork is public, even if the GHCR package is private.

## Update the homelab

Keep the existing Compose settings, including the database and secret key.
Replace the image for the Otari service with the following and remove any
local build directive for that service.

```yaml
services:
  otari:
    image: ghcr.io/bergercookie/otari:homelab
```

For a private package, run `docker login ghcr.io -u bergercookie` on the homelab
host and enter a GitHub personal access token (classic) with `read:packages` at
the password prompt. Then run these commands from the Compose directory.

```sh
docker compose pull otari
docker compose up -d --no-deps otari
```

To pin a build, use the complete image reference from its release notes.
For offline installation, download the matching archive and SHA256SUMS,
run `sha256sum --ignore-missing -c SHA256SUMS`, then load the archive with
`docker load -i otari-linux-amd64.tar.gz` (use arm64 on ARM). Use the pinned
image in Compose and run `docker compose up -d --no-deps --pull never otari`.
