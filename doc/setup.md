# Set up or update the Pi

On the provisioning computer, install Git, uv and Python 3.13. Put the
`reccy`, `recs`, `streamo`, `lyte` and `showco` checkouts side by side.
Run commands from the `showco` checkout. The guides use `showco` as shorthand
for `uv run showco`.

## Configure the installation

Edit `showco/provision/config.toml`. Check the Pi hostname, SSH user, web
port, target checkout directory, mixer addresses and media paths. Replace
the supplied Wi-Fi and Twitch settings with your own. Disable outputs
you won't use.

Keep passwords, stream keys and tokens in `showco/provision/secrets.toml`.
Use the same table names as the public settings. For example, to supply
the password for the configured home network, add this to the private file.

```toml
[networks.external.wifi.home]
password = "replace-with-your-password"
```

For Twitch authorization, save the full callback URL including its state
as `callback_url` under `[stream]` in the private file.

Keep the panel on a trusted network. It has no login. With external
access restricted, use the private show Wi-Fi or `showco panel` over SSH.

## Install

Use Raspberry Pi Imager to write the card with the matching hostname,
user, SSH key and Wi-Fi. Prepare the card while it's still in the Mac.

```sh
showco prepare-card
```

After ejection, insert the card into the Pi and power it on. Verify any
changed SSH host key before accepting it. Deploy and open the panel from
the provisioning computer.

```sh
showco deploy
showco panel
```

Leave the panel command running while you use the browser. Press Ctrl-C
to close the tunnel. Complete a [soundcheck](soundcheck.md).

## Update

Run `showco deploy` between shows. It can publish local changes, stop
services and reboot the Pi. Keep the checkouts clean and save any Pi-only
changes first. Use `showco deploy --remote` to install published revisions.

For an offline venue, see [split provisioning](media.md#transfer-at-the-venue).
