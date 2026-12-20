# DeltaRelay over SSH: add another person

This guide assumes the [first relay](REMOTE_SETUP_ADMIN.md) already works.
The new person will run DeltaRelay and OpenCode on their own PC and get a
separate relay process and data directory on the same server.

## 1. New person: generate and send your public key

On **your own PC**, generate an Ed25519 SSH key pair. Choose a different
filename if the example file already exists. Choose a passphrase when prompted.

```sh
key_file="$HOME/.ssh/id_ed25519_deltarelay"
mkdir -p -m 0700 "$HOME/.ssh"
ssh-keygen -t ed25519 -f "$key_file"
ssh-keygen -lf "${key_file}.pub"
```

**Send only `id_ed25519_deltarelay.pub`** to the administrator as a file
attachment by email or chat. The file without `.pub` is your private key; keep
it and its passphrase on your PC. The administrator can confirm the fingerprint
printed by the last command with you.

## 2. Administrator: receive the file and create an account

Save the `.pub` attachment on your PC and verify its fingerprint with the
sender. Set `public_key` to the saved file, `relay_user` to the new Linux
account name, and `admin_ssh` to your existing administrator login on the server.

```sh
public_key="$HOME/Downloads/id_ed25519_deltarelay.pub"
relay_user=relay-bob
admin_ssh=admin@relay.example.com
ssh_port=22

ssh-keygen -lf "$public_key"
```

Once you've verified the fingerprint, upload the public key to your account on
the server and connect:

```sh
scp -P "$ssh_port" "$public_key" "${admin_ssh}:${relay_user}.pub" &&
ssh -p "$ssh_port" "$admin_ssh"
```

On the server, set `relay_user` to the same name you used for the upload. This
example creates a new Debian or Ubuntu account:

```sh
relay_user=relay-bob
relay_home="/home/$relay_user"
public_key="$HOME/${relay_user}.pub"

ssh-keygen -lf "$public_key" &&
sudo adduser --disabled-password --gecos "" --home "$relay_home" "$relay_user" &&
sudo install -d -m 0700 -o "$relay_user" -g "$relay_user" "$relay_home/.ssh" &&
sudo install -m 0600 -o "$relay_user" -g "$relay_user" \
  "$public_key" "$relay_home/.ssh/authorized_keys"
```

For an existing account, add the public key while preserving any existing
`authorized_keys` entries. The person needs a regular account without sudo.
Leave the relay directory for DeltaRelay to create. Your first relay can keep
running.

Send the new person these connection details:

- The server hostname, their new Linux username, and the **SSH port**, usually `22`.
- The **server's SSH host-key fingerprint**. For an Ed25519 host key, get it
  on the server with `sudo ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`.
- An unused **preferred remote relay port**, for example `8797`. This is a
  separate setting from the SSH port. No public firewall rule is needed for it.

## 3. New person: verify your SSH login

Add this entry to `~/.ssh/config`, using the hostname, username, and SSH port
from the administrator. Set `IdentityFile` to the private key you generated in
step 1.

```sshconfig
Host deltarelay
    HostName YOUR_SERVER_HOSTNAME
    User YOUR_RELAY_USERNAME
    Port 22
    IdentityFile ~/.ssh/id_ed25519_deltarelay
    IdentitiesOnly yes
```

Run `ssh deltarelay` once and verify the server's host-key fingerprint before
accepting it. Exit the remote shell. Load your key into your SSH agent with
`ssh-add "$HOME/.ssh/id_ed25519_deltarelay"`, using your actual filename if it
differs. If no agent is running, start one with `eval "$(ssh-agent -s)"`, then
retry `ssh-add`. Run DeltaRelay from the same terminal so it can use the agent.
Verify that login works without prompts:

```sh
ssh -o BatchMode=yes -o StrictHostKeyChecking=yes deltarelay \
  'id -un; uname -sm; python3 --version'
```

## 4. New person: install your relay from your PC

Install Go 1.24+, `uv`, Python 3.14, and Node.js 22.22.2+ locally. The launcher
builds the dashboard using pnpm and its
[offline dependencies](DASHBOARD.md#build-entirely-offline). If you have a trusted
dashboard build from the same revision, put it in `web/dist/` in the checkout
before running the last command.

```sh
git clone https://github.com/BritoAlv/deltarelay.git
cd deltarelay
uv run ./deltarelay start --no-frontend
```

Open **http://127.0.0.1:8790/controls → Set up remote computer**. If the panel is
named **Set up remote host**, select **SSH host**. Fill in:

| Form field | Value |
| --- | --- |
| SSH alias or `user@host` | `deltarelay` |
| New remote directory | `~/.local/share/deltarelay` |
| SSH port | The SSH port the administrator gave you |
| Preferred remote relay port | The relay port the administrator gave you |

Confirm and wait for **Relay connected**. The directory is under your own
remote home, and setup creates your own token, cache, request journal, response
mailbox, and process files. If the preferred port is busy, DeltaRelay picks a
free one and saves the actual port. Local ports can stay the same on separate
PCs.

[Enable the plugin in your local OpenCode V2](SETUP.md#7-enable-the-opencode-v2-plugin),
send a short prompt, and confirm it appears in your DeltaRelay dashboard. For
daily use, run `uv run ./deltarelay start` from your checkout.

## 5. Administrator: verify the two relays

On the server, set `first_relay_user` to your original relay account. Use the
`relay_user` value from step 2, setting it again if you opened a new shell.

```sh
first_relay_user=relay-admin
for account in "$first_relay_user" "$relay_user"; do
  printf '%s:\n' "$account"
  sudo -u "$account" cat "/home/$account/.local/share/deltarelay/cache/.listener.json"
done
```

Expect different `port` and `pid` values. The assigned ports are reused on
restart. The Linux accounts and per-relay tokens isolate each person's files and
relay access. The server is still shared, and its administrator can access
relay data.
