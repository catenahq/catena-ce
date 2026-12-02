# reconcile/roles/payload

Installs the catena host engine payload -- the Go binaries every later role
dispatches -- onto the VPS, by extracting them from the public catena-admin
image. No container is deployed here.

## Why it runs right after docker

Roles later in `converge.yml` depend on the engines:

- `reconcile/roles/cloudflare_tunnel` dispatches `catena-cloudflared-sync`;
- `reconcile/roles/keycloak` and `reconcile/roles/oauth2_proxy` validate
  against the edge that engine brings up, probing `https://auth.<zone>/`
  through it.

Without the engine, a first converge on a host that already holds a
Cloudflare API token would defer the tunnel and then fail those probes
against an edge nobody configured. A tokenless install defers the tunnel for
a legitimate reason instead: the client enters the token in catena-admin
later, and the panel fires `cloudflared-sync` itself.

So the payload install runs straight after `bootstrap/roles/docker`, the only
thing it needs, and every role after it can assume `/usr/local/bin/catena-*`
exists.

## What it does

1. Installs the engines from `catena_admin_image`, the image the converge
   was started with.
2. Refuses the converge, before anything is pulled, copied out or run, when
   `catena_payload_image_digest` is empty: the converge named the image
   without a digest (see below).
3. Pulls that image, unless it is addressed by digest and already on the host:
   the image the panel runs always is, so the host's own converge does not
   depend on the registry answering.
4. Refuses, before anything is copied out or run, an image whose repo digests
   do not include `catena_payload_image_digest`, and says so when they do.
5. Refuses, before anything is copied out or run, an image built from another
   catena-ce tree than the one running this converge: it compares the hash the
   image records in `/usr/local/share/catena-ce/VENDOR.json` with this tree's,
   both named by `helpers/tree_hash.py`; a staged tree is named by hashing its
   files (`--verify`), so a file changed after staging is refused too. Engines
   under another version's roles
   leave a file one version hands to the other with no owner.
6. Resolves the image ID and compares it with `/etc/catena/.payload-image`.
   Equal means the installed engines already came from this image and the role
   stops there -- so a re-converge changes nothing.
7. Otherwise: empties `catena_payload_stage_dir` and creates it root-owned
   0700, `docker cp`s the payload tree into it out of a throwaway container,
   removes the container, and runs the image's own `install-ee-payload.sh`
   from there.
8. Writes the image ID into the marker.

On every converge it also removes `/var/lib/catena/templates-catalog.json`,
which no engine writes: they read each application's own compose file.

Step 1 is the reason the two halves cannot drift apart. The engines and the
shell come out of one image because the converge has one input for it:
`catena_admin_image` (`CATENA_ADMIN_IMAGE`). install-host.sh sets it to the
release it installs and catena-admin's `catena-converge` to the image the panel
runs, by digest. This role installs the engines from it, and
`reconcile/roles/catena-admin` reconciles the panel's service to the same image
several roles later.

`install-ee-payload.sh` copies the payload into its own release folder,
`/usr/local/lib/catena-releases/<id>/`, named by a hash of its content, then
switches the host to it: `/usr/local/bin/catena-*` and
`/usr/local/lib/catena/*` are links through
`/usr/local/lib/catena-releases/current`, which one rename points at the new
folder. It copies the dispatch drop-ins and systemd units, and does NOT enable
any unit. Enabling is the `catena-daily` engine's job, which keeps install and
activate two separate observable steps.

## The stage directory

Root runs the installer, and the installer installs whatever the tree holds:
the engines root runs through `/usr/local/bin`, units into
`/etc/systemd/system`, and dispatch drop-ins into
`/etc/catena/admin-actions.d`, which the root dispatcher sources.
So the tree comes out of the digest-checked image, as root, into a directory
only root writes. The panel is built with no root and no docker socket so that
a compromise of it does not become host root; a tree it could write would hand
that back.

The directory is emptied before every extract. The installer records each
file it installs in the manifest its prune reads, so a file an earlier image
left in the tree would be installed again and never withdrawn.

The panel's self-update (catena-admin
`payload/engines/stackupdate/selfupdate.go`) extracts into the same directory
the same way.

`tasks/validate.yml` checks that the marker holds the ID of the image this tree
runs (skipped when the engines are staged out of band), that the stage
directory, when present, is root:root 0700, and that the templates catalog cache
is absent.

## Marker semantics

The marker holds an image ID, not a timestamp or a bare "installed" flag:

- a re-converge against the same image reinstalls nothing (idempotency),
- an image upgrade reinstalls every engine (that is the update path),
- an engine deliberately placed on the host out of band survives a converge as
  long as the image has not moved. `activate_ee` ships a build-STAMPED
  `catena-daily` carrying the run's operator public key; an unconditional
  reinstall would replace it with an unstamped build and the scenario would
  then pass or fail for a reason unrelated to what it asserts.

A configuration run that applies only what changed selects this role when the
installed engines no longer match the payload manifest or the marker moved:
[change_set.yml](change_set.yml) declares them as a probe, because the
installer writes them where no ledger record sees.

## Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `catena_admin_image` | `CATENA_ADMIN_IMAGE` (catena-ce/ansible/playbooks/group_vars/all/main.yml) | the image the engines are extracted from, and the panel's |
| `catena_payload_stage_dir` | `/var/lib/catena/ee-payload-root` | root-owned stage the tree is extracted into and the installer runs from |
| `catena_payload_image_path` | `/usr/local/share/catena-ee` | payload tree inside the image |
| `catena_payload_marker` | `/etc/catena/.payload-image` | image ID the installed engines came from |
| `catena_payload_tree_root` | `{{ playbook_dir }}/../..` | the catena-ce tree this converge runs |
| `catena_payload_tree_record` | `/usr/local/share/catena-ce/VENDOR.json` | where the image records the tree it was built with |
| `catena_payload_pull` | `CATENA_PAYLOAD_PULL`, `true` | pull before extracting |
| `catena_payload_install` | `CATENA_PAYLOAD_INSTALL`, `true` | run the install at all |
| `catena_payload_image_digest` | `CATENA_PAYLOAD_IMAGE_DIGEST`, else the digest `catena_admin_image` carries | digest the image must resolve to before anything is extracted; empty refuses the converge |

## Which digest this asserts

The digest of the release that delivered the tree running this converge, read
off `catena_admin_image` (`CATENA_ADMIN_IMAGE`). An install names its release
as `repo:tag@sha256:...`, the reference
`catena-ce/ansible/helpers/fetch_release.py` resolved
and verified every byte of; a host's own converge (catena-admin
`catena-converge`) names the image the panel service runs by digest: the one
the service spec records, else the one that image carries on the host for its
repository, and refuses an image that carries none. The panel's update rolls
the service to the digest its pull resolved, and refuses a pull that resolves
none.

The check proves that the engines come from the very bytes the running tree
came from. It does not prove provenance: whoever named the digest is trusted,
and when an install is given only a tag that is the registry, so a compromised
registry passes it. Provenance is `cosign verify` against the keyless
signature catena-admin's publish workflow records, which needs cosign on the
host.

An image named by tag alone carries no digest, and the role refuses the
converge. An image built or loaded by hand on the server has none until it is
pushed to a registry and pulled from there.
