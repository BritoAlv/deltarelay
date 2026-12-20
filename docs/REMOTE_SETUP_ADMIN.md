# DeltaRelay over SSH: first installation

Use this guide to set up one relay for yourself on an existing Linux computer or
VPS. You'll run OpenCode and the DeltaRelay dashboard on your PC. The remote host
runs the relay under a dedicated, unprivileged SSH account.

## 1. Prepare the remote host

Use a trusted Linux amd64 or arm64 host with OpenSSH Server and Python 3. You
need an existing administrator login or console access to create the relay
account. The SSH server must allow local TCP forwarding. Only the SSH port
needs to be reachable from your PC; DeltaRelay listens on remote loopback.

On Debian or Ubuntu, install the prerequisites if they're missing:

```sh
sudo apt install openssh-server python3
```

Record the server's SSH host-key fingerprint so you can verify it from your PC.
For the server's Ed25519 host key, run this on the server:

```sh
sudo ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

## 2. Create your relay account

On your PC, generate a dedicated SSH key pair. If the filename already exists,
reuse that key or choose a new filename rather than overwriting it.

```sh
key_file="$HOME/.ssh/id_ed25519_deltarelay"
mkdir -p -m 0700 "$HOME/.ssh"
ssh-keygen -t ed25519 -f "$key_file"
```

From the same shell, copy the `.pub` file to the server using your **existing
administrator login**, then connect as that administrator. Change the example
login and port to match your server. The private key stays on your PC.

```sh
admin_ssh=admin@relay.example.com
ssh_port=22
relay_user=relay-admin

scp -P "$ssh_port" "${key_file}.pub" "${admin_ssh}:${relay_user}.pub" &&
ssh -p "$ssh_port" "$admin_ssh"
```

On the server, set `relay_user` to the same name. These commands are for a new
Debian or Ubuntu account:

```sh
relay_user=relay-admin
relay_home="/home/$relay_user"
public_key="$HOME/${relay_user}.pub"

ssh-keygen -lf "$public_key" &&
sudo adduser --disabled-password --gecos "" --home "$relay_home" "$relay_user" &&
sudo install -d -m 0700 -o "$relay_user" -g "$relay_user" "$relay_home/.ssh" &&
sudo install -m 0600 -o "$relay_user" -g "$relay_user" \
  "$public_key" "$relay_home/.ssh/authorized_keys"
```

For an existing account, add the public key to its `authorized_keys` while
preserving the existing keys. The relay account needs no sudo. Leave
`~/.local/share/deltarelay` for the installer to create.

## 3. Verify SSH from your PC

Add an entry to `~/.ssh/config`. Set `HostName`, `User`, `Port`, and
`IdentityFile` to match your server, relay account, and private key file.

```sshconfig
Host deltarelay
    HostName relay.example.com
    User relay-admin
    Port 22
    IdentityFile ~/.ssh/id_ed25519_deltarelay
    IdentitiesOnly yes
```

Run `ssh deltarelay` once and compare the host-key fingerprint with the one you
recorded before accepting it. Exit the remote shell. If your key has a
passphrase, load it into your SSH agent with `ssh-add "$key_file"` on your PC.
If no agent is running, start one with `eval "$(ssh-agent -s)"`, then retry
`ssh-add`. Run DeltaRelay from the same terminal so it can use the agent.
Verify the login works without prompts:

```sh
ssh -o BatchMode=yes -o StrictHostKeyChecking=yes deltarelay \
  'id -un; uname -sm; python3 --version'
```

## 4. Install DeltaRelay from your PC

Install Go 1.24+, `uv`, Python 3.14, and Node.js 22.22.2+ on your PC. The launcher
builds the dashboard using pnpm and its
[offline dependencies](DASHBOARD.md#build-entirely-offline). If you have a trusted
dashboard build from the same revision, put it in `web/dist/` in the checkout
before running the last command. You'll also need a local OpenCode V2
installation with a working provider connection.

```sh
git clone https://github.com/BritoAlv/deltarelay.git
cd deltarelay
uv run ./deltarelay start --no-frontend
```

Open **http://127.0.0.1:8790/controls** and select **Set up remote computer**.
If the panel is named **Set up remote host**, select **SSH host**.

| Form field | Value |
| --- | --- |
| SSH alias or `user@host` | `deltarelay` |
| New remote directory | `~/.local/share/deltarelay` |
| SSH port | `22` (use the port in your SSH config) |
| Preferred remote relay port | `8787` |

Confirm the setup and wait for **Relay connected**. DeltaRelay builds and
transfers the relay, generates its credentials, starts the remote process, and
saves the SSH tunnel configuration. If the preferred port is busy, setup picks
a free port and remembers the one it actually bound.

## 5. Verify OpenCode and use the relay

Follow the [local OpenCode V2 plugin setup](SETUP.md#7-enable-the-opencode-v2-plugin).
Send a short prompt in OpenCode and confirm the request appears in your local
DeltaRelay dashboard.

For daily use, run `uv run ./deltarelay start` from your checkout. The local
supervisor can recover the relay on its saved port after a host reboot,
preserving the relay's data. If the initial transfer was interrupted, use
**Resume remote setup…** in the dashboard.

When you're ready to share the server, follow [Add another person](REMOTE_SETUP_ADD_USER.md).
