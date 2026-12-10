# reconcile/roles/host_maintenance

The host's own upkeep, applied on every converge from either path, so a
change here reaches a host that converges itself: apt's settings, the host
resolving its own name, the baseline packages, the hold on the container
engine, Debian's unattended-upgrades and its origins, needrestart's restart policy, the journal's storage, the NTP
servers, the host mail agent kept off port 25, the settings the client changes
in catena-admin > Server settings, whether this host needs a reboot, the alert hub's
timer, the hourly licence check, the hourly origin check, the error reports to Catena support and the hourly verify hook
of each application. It runs right after `payload`.

## Packages, updates, journal, clock, mail agent

- `playbooks/tasks/apt_settings.yml` (the optional HTTP proxy, the dpkg lock
  timeout) and `playbooks/tasks/host_name_resolution.yml` (the hostname on
  `127.0.1.1`, cloud-init kept off `/etc/hosts`), shared with
  `bootstrap/roles/common`, which applies both before its first apt operation.
- `catena_baseline_packages` (in `playbooks/group_vars/all/main.yml`, shared
  with `bootstrap/roles/common`, which installs them at bootstrap).
- apt holds `catena_held_engine_packages` (in `playbooks/group_vars/all/main.yml`), so a dist-upgrade or a
  person's `apt upgrade` leaves the container engine to catena-admin's `catena-engine-upgrade`. A hold
  released by hand comes back on the next converge; `playbooks/uninstall.yml` releases it.
- `catena-git`, a system user with no login and no home, which
  `catena-apps` runs git as when it adds an application from a repository.
- `/etc/apt/apt.conf.d/20auto-upgrades` enables unattended-upgrades; its
  service and `apt-daily-upgrade.timer` are enabled. Nothing else on the host
  applies OS packages.
- `/etc/apt/apt.conf.d/51catena-origins` adds the stable point releases, the
  stable-updates suite and Tailscale's repository to Debian's security suite.
  Tailscale's signing key and source list are fetched again on every converge
  where `bootstrap/roles/tailscale` added them.
- `/etc/needrestart/conf.d/catena.conf` sets needrestart to restart the host
  services left on a replaced library after every apt run, and to leave
  `docker` and `containerd` for a restart of the host: under swarm, restarting
  either restarts every container.
- `/etc/systemd/journald.conf.d/10-catena.conf`: persistent, sealed journal.
  The sealing key is minted once by `bootstrap/roles/common`.
- `/etc/systemd/timesyncd.conf.d/10-catena.conf` lists Debian's NTP pool.
  timesyncd reads its fallback pool only when the network announces no server,
  so without it a dead server announced by DHCP keeps the clock unsynced.
- `/etc/systemd/resolved.conf.d/10-catena.conf` turns off systemd-resolved's
  LLMNR and mDNS responders where it is installed, so nothing listens on 5355.
- `exim4` is masked, and stopped if running, so port 25 stays free for the
  mail server.

## Time zone and locale

`COMMON_TIMEZONE` and `COMMON_LOCALE` live in the store; the role applies them
on every converge (`timedatectl set-timezone`, then the locale uncommented in
`/etc/locale.gen` and `locale-gen`). Unset, the host runs on America/Toronto
and generates en_CA.UTF-8. A zone the host does not know is reported and left
unapplied, and a locale `/etc/locale.gen` does not list changes nothing, so a
value typed in the panel never fails a converge.

## Why the reboot probe exists

Debian's `unattended-upgrades` applies the OS updates on a Catena host (this
role configures it), and it does not reboot:
`Unattended-Upgrade::Automatic-Reboot` is off, because a reboot is downtime for
every application on the box and choosing when belongs to whoever answers for
that.

That leaves a gap this role fills. A kernel, libc or systemd update installs,
the host reports itself patched, and the running code is still the old code
until somebody boots it. A patch nobody has rebooted into is the same shape of
problem as a backup nobody has verified.

## What it does

`catena-reboot-check.timer` runs `catena-reboot-check` at boot and hourly. The
script and both units ship in the catena-admin payload; this role enables the
timer. The probe reads `/var/run/reboot-required` and, when `needrestart` is
installed, the services still running on replaced libraries. It reports to the
alert hub (below) while a reboot is pending and again when it is not. The panel
asks the probe itself (`catena-reboot-check --report`) when a page loads. The
role removes any `/var/lib/catena/reboot-required.json` and any
`/etc/catena/reboot-check.env` left on the host.

The alert hub sends the message on the transition when the administrator has
turned that alert on in catena-admin > Monitoring > Alert settings, so a person is told once when
the host starts needing a reboot. No second alert path exists to configure, or
to forget to configure.

Services on replaced libraries are reported and do not page: needrestart has
already restarted the ones it may, and the ones left (the container engine
among them) wait for the same restart the kernel does.

## What it will never do

Reboot. The probe has no path that boots the host, and adding one would move a
decision about downtime from a person to a timer.

## The alert hub

`catena-alert.timer` runs `catena-alert tick` every minute: it reads the Alerts
settings in the store on every run, sends the alerts the administrator turned
on to the email list and the webhook addresses, and sends nothing for a type
that is off. Its timer ships and is enabled as the licence check's is.

## The licence check

`catena-license-refresh.timer` runs `catena-license refresh` every hour, at a
fixed offset into the hour for each host: the one call the host makes to Polar
about the licence key in its store, recorded where the panel and the engines
read it. With no key it asks nothing. The binary and both units ship in the
catena-admin payload; this role enables the timer on every host, whatever its
edition.

A converge that installs the payload fails when the timer is not on the host
afterwards; a converge on a host whose payload is staged out of band
(`CATENA_PAYLOAD_INSTALL=false`) says so and leaves the timer to the first
converge after the payload lands.

## The origin check

`catena-origin-check.timer` runs `catena-origin-check` every hour, after a random delay of up to an hour. The binary and both units ship in the catena-admin payload; this role enables the timer on every host, whatever its edition, treats a missing timer as it treats the licence check's, and its validate tasks check the timer is enabled and active.

## The error reports

`catena-error-report.timer` runs `catena-error-report run` every five minutes:
while the store holds `ERROR_REPORTS_TO_SUPPORT=on`, which the administrator
sets in catena-admin > Server settings > Subscription and support, it sends Catena support the problems of
Catena's own checks whenever they change, and switched off it withdraws the
server. Its unit runs only while the licence is active. The binary and both
units ship in the catena-admin payload; this role enables the timer on every
host, whatever its edition and whatever the switch says, and treats a missing
timer as it treats the licence check's.

## The application verify

`catena-app-verify.timer` runs `catena-apps verify --all` every hour: the
verify hook of each application whose compose file declares one runs in a task
of its service, and a failure goes to the maintenance feed once, until the hook
passes again. The binary and both units ship in the catena-admin payload; this
role enables the timer on every host, whatever its edition, and treats a missing
timer as it treats the licence check's.

## The pinned report

`catena-pinned-report.timer` runs `catena-stack-update-managed --pinned-report` daily at 02:00: it names the version each service that a label keeps off the automatic updates can move to, chosen as the maintenance's updates choose it, and moves nothing. Its binary and units ship, and its timer is enabled and checked, as the application verify's are.

## The boot units

`catena-backup-mode-release.service` takes the applications a cut-short backup left in their backup mode out of it, and `catena-app-mount-hold.service` stops at start-up the applications whose listed disk is not mounted. Both ship in the catena-admin payload and run once at boot on every host, whatever its edition. This role enables them without starting them, and treats a missing unit as it treats the licence check's timer.

`catena-update-resume.service` finishes or puts back an update of Catena that did not end, and runs only while the update's journal exists. It ships in the catena-admin payload, runs once at boot, and the units of an update start it when they fail. This role enables it on every host without starting it, and treats a missing unit as it treats the licence check's timer.
