"""remote.py against a real SSH server in this process (paramiko's own server
side): the host key trusted on first contact and refused once it changes, a
login with the key or not at all, a command's output streamed back, files
sent, the provider's password login that changes an expired password, and the
panel forward.

Run: uv run pytest installer/tests/test_remote.py
"""
from __future__ import annotations

import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import paramiko
import pytest

from catena_installer import remote

pytestmark = pytest.mark.skipif(shutil.which("ssh-keygen") is None,
                                reason="needs ssh-keygen")


class _Server(paramiko.ServerInterface):
    """Accepts `client_key` for ops; answers the commands the installer
    sends; opens direct-tcpip channels."""

    def __init__(self, client_key: paramiko.PKey, files: dict):
        self.client_key, self.files = client_key, files
        self.destinations: dict[int, tuple[str, int]] = {}

    def get_allowed_auths(self, username):
        return "publickey"

    def check_auth_publickey(self, username, key):
        if username == "ops" and key.asbytes() == self.client_key.asbytes():
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_direct_tcpip_request(self, chanid, origin, destination):
        self.destinations[chanid] = destination
        return paramiko.OPEN_SUCCEEDED

    def check_channel_exec_request(self, channel, command):
        threading.Thread(target=self._exec, args=(channel, command.decode()),
                         daemon=True).start()
        return True

    def _exec(self, channel, command):
        # After paramiko has answered the exec request, which it does once
        # check_channel_exec_request returns.
        time.sleep(0.1)
        if command.startswith("mktemp"):
            channel.sendall(b"/tmp/catena-install.test\n")
            status = 0
        elif command.startswith("umask 077 && cat > "):
            path = command.split("cat > ", 1)[1].strip("'")
            data = b""
            while chunk := channel.recv(4096):
                data += chunk
            self.files[path] = data
            status = 0
        else:
            channel.sendall(b"first line\nsecond line\nno newline")
            status = 3
        channel.send_exit_status(status)
        channel.close()


class _Typed:
    """What the installer types into a terminal, line by line."""

    def __init__(self, chan, echo: bool):
        self.chan, self.echo, self.pending = chan, echo, b""

    def line(self) -> str:
        while b"\n" not in self.pending:
            data = self.chan.recv(1024)
            if not data:
                raise EOFError
            if self.echo:
                self.chan.send(data.replace(b"\n", b"\r\n"))
            self.pending += data
        line, self.pending = self.pending.split(b"\n", 1)
        return line.decode()

    def echo_the_rest(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.chan.recv_ready():
                self.pending += self.chan.recv(1024)
            time.sleep(0.01)
        self.chan.send(self.pending.replace(b"\n", b"\r\n"))


class _ProviderLogin(_Server):
    """debian's first login with an expired password, as OpenSSH gives it
    (session.c do_pwchange): passwd on the terminal, which echoes what was
    typed after the retype, runs none of it and ends the session. The next
    login, with the new password, gets a shell."""

    def __init__(self, state: dict):
        super().__init__(None, {})
        self.state = state

    def get_allowed_auths(self, username):
        return "password"

    def check_auth_password(self, username, password):
        if username == "debian" and password == self.state["password"]:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_pty_request(self, *args):
        return True

    def check_channel_shell_request(self, channel):
        session = self._passwd if self.state["expired"] else self._shell
        threading.Thread(target=session, args=(channel,), daemon=True).start()
        return True

    def _passwd(self, chan):
        typed = _Typed(chan, echo=False)
        chan.send(b"WARNING: Your password has expired.\r\n"
                  b"Changing password for debian.\r\nCurrent password: ")
        current = typed.line()
        chan.send(b"\r\nNew password: ")
        new = typed.line()
        chan.send(b"\r\nRetype new password: ")
        if current == self.state["password"] and typed.line() == new:
            typed.echo_the_rest(0.3)
            self.state.update(password=new, expired=False)
            chan.send(b"\r\npasswd: password updated successfully\r\n")
        chan.send_exit_status(0)
        chan.close()

    def _shell(self, chan):
        typed = _Typed(chan, echo=True)
        while (line := typed.line()) != "exit":
            if ">> ~/.ssh/authorized_keys" in line:
                self.state["appended"] += 1
            command, _, marker = line.rpartition("; echo ")
            if command:
                chan.send(marker.replace("''", "").encode() + b"\r\n")
        chan.send_exit_status(0)
        chan.close()


def _serve(host_key, make_iface) -> int:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)

    def connection(conn):
        iface = make_iface()
        transport = paramiko.Transport(conn)
        transport.add_server_key(host_key)
        try:
            transport.start_server(server=iface)
        except (paramiko.SSHException, OSError, EOFError):
            return  # a probe that hung up after reading the host key
        # Held, or a session channel closes when it is collected.
        sessions = []
        while transport.is_active():
            chan = transport.accept(1)
            if chan is None:
                continue
            if chan.get_id() not in iface.destinations:
                sessions.append(chan)
                continue
            target = socket.create_connection(("127.0.0.1", iface.destinations[chan.get_id()][1]))
            threading.Thread(target=remote._pipe, args=(target, chan), daemon=True).start()

    def accept():
        while True:
            conn, _ = listener.accept()
            threading.Thread(target=connection, args=(conn,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return listener.getsockname()[1]


def _keygen(path: Path, passphrase: str = "") -> Path:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", passphrase, "-f", str(path)],
                   check=True)
    return path


@pytest.fixture
def client_key(tmp_path) -> Path:
    return _keygen(tmp_path / "id_ed25519")


@pytest.fixture
def server(tmp_path, client_key):
    host_key = paramiko.RSAKey.generate(2048)
    files: dict = {}
    key = remote.load_key(client_key)
    port = _serve(host_key, lambda: _Server(key, files))
    return {"port": port, "files": files, "host_key": host_key,
            "known": tmp_path / "known_hosts"}


def _connect(server, key, **kw):
    return remote.connect_key("127.0.0.1", server["port"], "ops", key,
                              known_hosts=server["known"], **kw)


def test_the_first_key_is_trusted_and_recorded_once(server, client_key):
    _connect(server, client_key).close()
    _connect(server, client_key).close()
    lines = server["known"].read_text().splitlines()
    name = remote.known_name("127.0.0.1", server["port"])
    assert lines == [f"{name} ssh-rsa {server['host_key'].get_base64()}"]


def test_a_command_streams_its_lines_and_its_status(server, client_key):
    session = _connect(server, client_key)
    seen: list[str] = []
    assert session.run("anything", seen.append) == 3
    assert seen == ["first line", "second line", "no newline"]
    session.close()


class _SilentChannel:
    """A channel whose close never arrived: recv times out forever and no exit
    status comes."""

    def set_combine_stderr(self, flag): pass
    def settimeout(self, timeout): pass
    def exec_command(self, command): pass
    def exit_status_ready(self): return False
    def close(self): pass

    def recv(self, n):
        raise socket.timeout()


class _DyingTransport:
    """Active for `lives` checks, then inactive."""

    def __init__(self, lives):
        self.lives = lives

    def open_session(self):
        return _SilentChannel()

    def is_active(self):
        self.lives -= 1
        return self.lives >= 0


def test_a_command_on_a_dead_connection_is_a_remote_error(monkeypatch):
    monkeypatch.setattr(remote, "POLL", 0.01)
    session = remote.Session(_DyingTransport(2), "ops", "203.0.113.10")
    with pytest.raises(remote.Lost, match="connection to 203.0.113.10 was lost"):
        session.run("anything", lambda line: None)


def test_a_connection_reset_under_a_command_is_lost(monkeypatch):
    """A reset arrives from recv, not from the keepalive; the leg is followed
    again rather than reported as a failure (install._leg)."""
    class Reset(_SilentChannel):
        def recv(self, n):
            raise ConnectionResetError(104, "Connection reset by peer")

    transport = _DyingTransport(10**6)
    transport.open_session = Reset
    with pytest.raises(remote.Lost, match="Connection reset by peer"):
        remote.Session(transport, "ops", "203.0.113.10").run("anything", lambda line: None)


def test_a_command_on_a_closed_connection_is_lost():
    class Closed(_DyingTransport):
        def open_session(self):
            raise paramiko.SSHException("SSH session not active")

    with pytest.raises(remote.Lost, match="before a command could start"):
        remote.Session(Closed(0), "ops", "203.0.113.10").run("anything", lambda line: None)


def test_a_command_silent_past_its_silence_bound_is_abandoned(monkeypatch):
    monkeypatch.setattr(remote, "POLL", 0.01)
    session = remote.Session(_DyingTransport(10**6), "ops", "203.0.113.10")
    with pytest.raises(remote.Silent):
        session.run("anything", lambda line: None, silence=0.05)


def test_a_command_that_keeps_printing_outlives_its_silence_bound(monkeypatch):
    monkeypatch.setattr(remote, "POLL", 0.01)

    class Chatty(_SilentChannel):
        def __init__(self):
            self.left = 20

        def recv(self, n):
            time.sleep(0.01)
            self.left -= 1
            return b"line\n" if self.left > 0 else b""

        def exit_status_ready(self): return True
        def recv_exit_status(self): return 0

    transport = _DyingTransport(10**6)
    transport.open_session = Chatty
    seen: list[str] = []
    assert remote.Session(transport, "ops", "203.0.113.10").run(
        "anything", seen.append, silence=0.05) == 0
    assert len(seen) == 19


def test_a_missing_exit_status_on_a_dead_connection_is_a_remote_error(monkeypatch):
    monkeypatch.setattr(remote, "POLL", 0.01)

    class Ended(_SilentChannel):
        def recv(self, n):
            return b""

    transport = _DyingTransport(2)
    transport.open_session = Ended
    with pytest.raises(remote.RemoteError, match="was lost"):
        remote.Session(transport, "ops", "203.0.113.10").run("anything", lambda line: None)


def test_a_connection_sends_keepalives(server, client_key, monkeypatch):
    seen: list[int] = []
    original = paramiko.Transport.set_keepalive
    monkeypatch.setattr(paramiko.Transport, "set_keepalive",
                        lambda self, interval: (seen.append(interval), original(self, interval)))
    _connect(server, client_key).close()
    assert seen == [remote.KEEPALIVE]


def test_files_go_up_through_the_shell(server, client_key):
    session = _connect(server, client_key)
    directory = session.upload({"env": b"HOST_PUBLIC_IP=203.0.113.10\n"})
    session.close()
    assert directory == "/tmp/catena-install.test"
    assert server["files"] == {
        "/tmp/catena-install.test/env": b"HOST_PUBLIC_IP=203.0.113.10\n"}


def test_a_key_the_server_does_not_accept_is_refused(server, tmp_path):
    with pytest.raises(remote.AuthRefused):
        _connect(server, _keygen(tmp_path / "other"))


def _trust_another_key(server) -> str:
    name = remote.known_name("127.0.0.1", server["port"])
    other = paramiko.RSAKey.generate(2048)
    server["known"].write_text(f"{name} ssh-rsa {other.get_base64()}\n")
    return other.get_base64()


def test_a_changed_host_key_is_refused_and_nothing_is_written(server, client_key):
    _trust_another_key(server)
    before = server["known"].read_text()
    with pytest.raises(remote.HostKeyChanged) as raised:
        _connect(server, client_key)
    assert server["known"].read_text() == before
    assert raised.value.offered.startswith("ssh-rsa SHA256:")
    assert raised.value.offered not in raised.value.trusted


def test_a_reinstalled_server_replaces_the_trusted_key(server, client_key):
    _trust_another_key(server)
    _connect(server, client_key, reinstalled=True).close()
    lines = server["known"].read_text().splitlines()
    assert len(lines) == 1 and server["host_key"].get_base64() in lines[0]
    _connect(server, client_key).close()


def test_the_probe_names_both_keys_and_records_nothing(server):
    assert remote.changed("127.0.0.1", server["port"], server["known"]) == ([], "")
    assert not server["known"].exists(), "a probe recorded the first key it saw"
    _trust_another_key(server)
    trusted, offered = remote.changed("127.0.0.1", server["port"], server["known"])
    assert len(trusted) == 1 and offered.startswith("ssh-rsa SHA256:")


def test_nothing_listening_is_a_remote_error(tmp_path, client_key):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    with pytest.raises(remote.Unreachable, match="nothing answers SSH at"):
        remote.connect_key("127.0.0.1", port, "ops", client_key,
                           known_hosts=tmp_path / "known_hosts")


def test_a_key_with_a_passphrase_is_named_as_such(tmp_path):
    with pytest.raises(remote.RemoteError, match="passphrase"):
        remote.load_key(_keygen(tmp_path / "locked", "secret"))


def test_an_expired_provider_password_is_changed_then_the_key_added(tmp_path):
    """The session passwd ends is logged into again with the new password:
    its echo of what was typed after the retype is not a shell answering."""
    state = {"password": "from-the-provider", "expired": True, "appended": 0}
    port = _serve(paramiko.RSAKey.generate(2048), lambda: _ProviderLogin(state))
    remote.install_key_with_password("127.0.0.1", port, "debian", state["password"],
                                     "ssh-ed25519 AAAA catena",
                                     known_hosts=tmp_path / "known_hosts")
    assert not state["expired"] and state["password"] != "from-the-provider"
    assert state["appended"] == 1


def test_the_forward_reaches_the_servers_loopback(server, client_key):
    """A connection to the local port lands on the server's loopback port,
    as `ssh -L` does; a local port already taken gets another one."""
    panel = socket.socket()
    panel.bind(("127.0.0.1", 0))
    panel.listen(1)
    panel_port = panel.getsockname()[1]

    def answer():
        conn, _ = panel.accept()
        conn.sendall(b"panel:" + conn.recv(64))
        conn.close()

    threading.Thread(target=answer, daemon=True).start()
    forward = remote.Forward(_connect(server, client_key), [panel_port])
    try:
        assert forward.local[panel_port] != panel_port
        with socket.create_connection(("127.0.0.1", forward.local[panel_port])) as conn:
            conn.sendall(b"hello")
            assert conn.recv(64) == b"panel:hello"
        assert forward.url(panel_port) == f"http://127.0.0.1:{forward.local[panel_port]}/"
    finally:
        forward.close()
