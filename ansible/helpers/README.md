# Helpers

Python shared by more than one caller: the roles in
`../bootstrap/roles/` and `../reconcile/roles/`, the install on the
server (`../install-host.sh`), and the installer on the client's machine
(catena-ce `installer/`), which carries `fetch_release.py` and what it
imports to the server before the release is there. Each module's
docstring says what it does.

`onbox_config.py` is the only sanctioned writer of the on-box config
store. The catena-admin payload installs it as
`/usr/local/bin/catena-onbox-config`, with
`../scripts/catena-restic-key.py`: the panel image's dispatch drop-in
runs them, and an image ships every command it authorises. It also puts
`public_https.py` in its lib, where the gated-route verifier imports it.

`tree_hash.py` names a tree by the hash of what an image ships of it, and
`--verify` proves a staged tree is that tree. `change_set.py plan` chooses the
units of a configuration run (a role of `../playbooks/reconcile.yml`, keycloak
in two) whose inputs differ from the ledger's record and prints the tags that
run them. Every unit's inputs hold the whole on-box store, every role's
defaults, the shared files and the host files `change_set.yml` here lists; a
role's own `change_set.yml` declares how it splits, what it owns and what it
runs with. It also reads the files, systemd units, swarm services
and probes each unit owns, and `commit` records them after a run that ended ok
(`../playbooks/callback_plugins/catena_ledger.py` saves what the run wrote).

Unit tests for these live in `../tests/unit/`.
