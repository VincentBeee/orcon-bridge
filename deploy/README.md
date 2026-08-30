# Deploying to the Pi

The bridge runs as a plain `systemd` service on the same Raspberry Pi as
the MQTT broker and Home Assistant (`192.168.1.221`). No container.

Paths below assume the checkout is `/home/vincentbee/orcon-bridge` and the
Pi user is `vincentbee` — adjust `orcon-bridge.service` (and the commands)
if yours differ.

## First install

```bash
# on the Pi
cd ~
git clone https://github.com/VincentBeee/orcon-bridge.git
cd orcon-bridge

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env        # then edit if broker host / device IDs differ
```

**Verify the decoder actually installed** (see the piwheels note below):

```bash
.venv/bin/python -c "from ramses_rf.payloads import PAYLOAD_REGISTRY as P; print(len(P), 'codes')"
```

Must print a number (~50), not a traceback. If it fails, `requirements.txt`
already works around it — re-run the `pip install`; if it still fails, force
the PyPI wheel:

```bash
.venv/bin/pip install --no-cache-dir --force-reinstall \
  --index-url https://pypi.org/simple "ramses_rf==0.60.1"
```

> **Why:** Raspberry Pi OS's `/etc/pip.conf` adds `piwheels.org` as an extra
> index, and piwheels serves a **broken `ramses_rf` 0.60.1 wheel** (3.9 kB,
> metadata only, no package). pip prefers it; `import ramses_rf` then fails,
> and the bridge would run but decode nothing. `requirements.txt` pins
> `ramses_rf` to the real PyPI wheel by URL to dodge this. The bridge also
> now refuses to start if the decoders aren't importable (loud CRITICAL in
> the journal + `failed` unit state) rather than publishing silence.

`.env` is git-ignored and lives only on the Pi. `src/main.py` reads it
from the working directory via `python-dotenv`, and the service sets
`WorkingDirectory=` to the checkout, so no `EnvironmentFile=` is needed.

Smoke-test before enabling the service:

```bash
.venv/bin/python src/main.py --read-only   # Ctrl+C after a few frames
```

Then install the unit:

```bash
sudo cp deploy/orcon-bridge.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now orcon-bridge
systemctl status orcon-bridge
```

## Updating

```bash
cd ~/orcon-bridge
git pull
.venv/bin/pip install -r requirements.txt   # only if requirements changed
sudo systemctl restart orcon-bridge
```

## Logs / control

```bash
journalctl -u orcon-bridge -f          # live service output
sudo systemctl restart orcon-bridge
sudo systemctl stop orcon-bridge       # e.g. before running a CLI one-shot
```

The bridge also writes its own rolling file (`LOG_FILE` in `.env`, default
`orcon-bridge.log` in the checkout).

## Running a CLI one-shot while the service is installed

The one-shot modes (`--send`, `--boost`, `--scan-params`, `--set-param`,
`--remove-ha`) connect, act, and exit — they don't conflict with the
running service, so you can run them without stopping it:

```bash
.venv/bin/python src/main.py --send medium
```
