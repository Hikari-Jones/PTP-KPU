# Deploying PTP-KPU on a local All-in-One (AIO) PC

This guide turns one office AIO PC into the server for the PTP-KPU website. Staff
open it in a browser like any other website; all data and the KIRANA AI model stay
on that PC.

```
 Staff browsers ──HTTPS──▶ AIO PC ─┬─ Caddy (HTTPS, port 443)            ← installed on the host
 (office LAN, or VPN)              └─▶ 127.0.0.1:8080 ── nginx (frontend container)
                                                     └─▶ backend (FastAPI + KIRANA model)
                                                          └─▶ MySQL 8 (container)
                                       Volumes: mysql_data · uploads · backups · kirana_models
```

---

## 1. Hardware and operating system

| Item | Minimum | Recommended |
|---|---|---|
| RAM | 8 GB | **16 GB**: the AI model alone uses ~3 GB while answering |
| CPU | 4 cores | 6+ cores (AI answers are CPU-bound; no GPU needed) |
| Disk | 60 GB free SSD | 250 GB+ SSD (uploads and backups grow over time) |
| Network | Wired Ethernet | Wired Ethernet + fixed IP (DHCP reservation on the router) |
| Power | — | **UPS**, and BIOS "Restore on AC power loss = Power On" |

**Operating system: Ubuntu Server 24.04 LTS is recommended** over Windows:

- Docker Engine on Linux is free. Docker Desktop (the Windows option) needs a paid
  subscription for government organisations. Check Docker's current terms.
- On Linux, Docker starts at boot with no user logged in. Docker Desktop on Windows
  normally starts only after someone logs in.
- Linux keeps the real client IP addresses, which the login brute-force protection uses.

If the PC must stay on Windows 11: install Docker Desktop (WSL 2 backend), enable
"Start Docker Desktop when you sign in", configure Windows to sign in automatically,
and install Caddy for Windows. The steps below otherwise stay the same.

## 2. Prepare the server (Ubuntu)

```bash
sudo timedatectl set-timezone Asia/Makassar          # WITA (Manado)
sudo apt update && sudo apt -y upgrade
sudo apt -y install unattended-upgrades git openssl
curl -fsSL https://get.docker.com | sudo sh           # Docker Engine + compose plugin
sudo usermod -aG docker $USER && newgrp docker
sudo systemctl enable docker
```

Reserve a fixed IP for the AIO in the office router (e.g. `192.168.1.50`).

## 3. Put the project on the server and configure secrets

```bash
sudo mkdir -p /opt/ptp-kpu && sudo chown $USER /opt/ptp-kpu
git clone <repository-url> /opt/ptp-kpu      # or copy the folder from a USB drive
cd /opt/ptp-kpu
```

Create `/opt/ptp-kpu/.env` with **new random values**. Never reuse the examples or
development values, and never commit this file:

```bash
cat > .env <<EOF
SECRET_KEY=$(openssl rand -hex 32)
MYSQL_ROOT_PASSWORD=$(openssl rand -hex 16)
MYSQL_PASSWORD=$(openssl rand -hex 16)
EOF
chmod 600 .env
```

Then open the file with `nano .env` and add the administrator by hand. Do not type
these lines inside the `cat <<EOF` block above: the shell would change `$`, backticks
and backslashes in the password.

```
BOOTSTRAP_ADMIN_NIP=<18-digit NIP of the administrator>
BOOTSTRAP_ADMIN_NAME=<full name>
BOOTSTRAP_ADMIN_PASSWORD=<8 to 128 characters, 12 or more recommended>
```

The NIP must be exactly 18 digits, because the login page accepts nothing else. A
password that contains `$` or `#` goes in single quotes, for example
`BOOTSTRAP_ADMIN_PASSWORD='S4ndi$Rahasia'`; the quotes are not part of the password.

## 4. Build, download the AI model, start

```bash
cd /opt/ptp-kpu
docker compose -f docker-compose.production.yml build
# Download the 2.1 GB AI model once, while the PC has internet:
docker compose -f docker-compose.production.yml run --rm backend python -m kirana_llm --download
docker compose -f docker-compose.production.yml up -d
docker compose -f docker-compose.production.yml ps        # all three should be "healthy"/"running"
curl http://127.0.0.1:8080/health/ready                   # {"status":"ready"}
```

On first start, the backend sees the empty database and runs `bootstrap.py`
automatically: it creates the tables and **one** administrator from the `.env`
values, with no demo data.

If `up -d` reports that the backend is unhealthy, or `ps` shows it as restarting, run
`docker compose -f docker-compose.production.yml logs --tail 20 backend`. A line that
starts with `bootstrap.py:` names the `.env` value to correct. Correct `.env` and run
`up -d` again (a restart is not enough).

> **Do not run `setup_local_database.py` on the real server.** It seeds demo
> accounts whose passwords (`admin123`, `123456`) are public.

Log in as the bootstrap administrator, then create departments (Bagian), users,
budget years, and so on.

**The administrator account always follows `.env`.** On every later start the backend
applies the same three values again: the account with `BOOTSTRAP_ADMIN_NIP` is made an
active administrator with `BOOTSTRAP_ADMIN_PASSWORD` and `BOOTSTRAP_ADMIN_NAME`. To
change the administrator's NIP or password, edit `.env` and run
`docker compose -f docker-compose.production.yml up -d` again (a plain `restart` does
not read `.env` again). To confirm it, read
`docker compose -f docker-compose.production.yml logs backend`: a line
`Akun administrator ...` with `dibuat`, `disamakan dengan .env` or `sudah sesuai .env`
means the values were applied; `tidak diterapkan: ...` names a rejected value. Then log
in with the new NIP and password.

- A NIP that is not registered yet creates a new administrator. A NIP that already
  belongs to an employee turns that employee's account into the administrator: its
  password and name are replaced. The previous administrator stays active until it is
  deactivated under *Kelola User*.
- While `BOOTSTRAP_ADMIN_PASSWORD` is set, a password, name, role or active flag that is
  changed for this account inside the app returns to the `.env` value at the next start.
  To manage the account inside the app instead, remove the `BOOTSTRAP_ADMIN_PASSWORD`
  line from `.env` after the first start and run `up -d` again; the backend then leaves
  the account alone.

## 5. Make it reachable as a website (HTTPS)

The compose file publishes the site on `127.0.0.1:8080` only, so it is not yet
reachable from other PCs. Put **Caddy** in front: it adds HTTPS and listens on the network.

```bash
sudo apt -y install caddy
sudo tee /etc/caddy/Caddyfile >/dev/null <<'EOF'
# Office-internal name (add it to the router's DNS or each PC's hosts file),
# or replace with the AIO's IP, e.g.  https://192.168.1.50 {
ptp-kpu.lan {
    tls internal                 # Caddy's own local certificate authority
    encode gzip
    reverse_proxy 127.0.0.1:8080 {
        flush_interval -1        # stream KIRANA answers immediately
    }
}
EOF
sudo systemctl reload caddy
sudo ufw allow 22/tcp && sudo ufw allow 443/tcp && sudo ufw allow 80/tcp && sudo ufw enable
```

- **Name resolution:** add `ptp-kpu.lan → 192.168.1.50` in the router's local
  DNS, or add `192.168.1.50  ptp-kpu.lan` to `C:\Windows\System32\drivers\etc\hosts`
  on each staff PC.
- **Trust the certificate:** with `tls internal`, staff browsers show a warning
  until Caddy's root certificate is installed on their PCs. Copy
  `/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt` and install it
  under *Trusted Root Certification Authorities* (by hand or via Group Policy).
- The nginx config already reads the client IP that Caddy forwards, so the login
  rate limit (5 attempts per minute) applies to each staff PC separately.

Staff now open **https://ptp-kpu.lan**.

### Access from outside the office

Choose based on how sensitive the data is:

| Option | How | Notes |
|---|---|---|
| **Tailscale (recommended)** | Install Tailscale on the AIO and on staff laptops | Private, end-to-end encrypted, no router changes, works behind ISP CGNAT. Not publicly exposed. |
| Cloudflare Tunnel | `cloudflared` sidecar in `docker-compose.production.yml` (`--profile cloudflare`) → `https://ptp.yourdomain.go.id` | Works without a public IP or port forwarding. Protect the hostname with **Cloudflare Zero Trust Access** (email OTP / office IP allow-list). |
| Port forwarding | Router forwards 443 → AIO; a real domain with Caddy obtaining a Let's Encrypt certificate | Needs a static public IP (many Indonesian ISPs use CGNAT). Exposes the server to the whole internet; needs a security review first. |

#### Running with Cloudflare Tunnel (`--profile cloudflare`)

1. In Cloudflare Dashboard (**Zero Trust → Networks → Tunnels**), open your named tunnel (e.g., `ptp-kpu`) and add a **Public Hostname** pointing to:
   - **Type:** `HTTP`
   - **URL:** `frontend:80` (Docker internal service name — or `127.0.0.1:8081` if running `cloudflared` directly on the Linux host)
2. Copy the Tunnel Token into `/opt/ptp-kpu/.env` on your Linux AIO (never commit `.env`):
   ```bash
   CLOUDFLARE_TUNNEL_TOKEN=<paste-your-tunnel-token>
   KIRANA_IDLE_UNLOAD_MINUTES=60
   ```
   The token is read only from this `.env` line: `docker-compose.production.yml` hands it to
   `cloudflared` as an environment variable, so it never appears in a command or in a file
   that is committed. Write it on one line without spaces or quotes. After changing it,
   run the `up -d` command of step 3 again. If `ps` shows `cloudflared` as restarting,
   read its log: `"cloudflared tunnel run" requires the ID or name of the tunnel` means
   the token is empty, and `Provided Tunnel token is not valid.` means it is still the
   placeholder, cut off, or has extra characters.
3. Start the full stack including `cloudflared`:
   ```bash
   cd /opt/ptp-kpu
   docker compose -f docker-compose.production.yml --profile cloudflare up -d --build
   docker compose -f docker-compose.production.yml --profile cloudflare ps
   ```
4. *(Strongly recommended)* Enable **Cloudflare Access** in Zero Trust and attach a reusable Allow policy (e.g., KPU staff emails via One-Time PIN or office IP allow-list) to your public hostname so the portal is never exposed openly to internet scanners.

## 6. Keep it running

**Automatic start:** containers use `restart: unless-stopped` and Docker starts
at boot, so after a power cut the site returns by itself (with the BIOS setting above).

**Backups:** admins create ZIPs in the app under *Cadangan Sistem*. They are stored
on the same PC, so copy them somewhere else every night, for example to a USB/NAS
mounted at `/mnt/backup`:

```bash
# crontab -e   (runs at 23:30 daily)
30 23 * * * cd /opt/ptp-kpu && docker compose -f docker-compose.production.yml cp backend:/app/backups/. /mnt/backup/ptp-kpu/
```

Practise a restore once before go-live (RUNBOOK.md → *Backup and restore*).

**Updating to a new version:**

Check `.env` first. The backend applies `BOOTSTRAP_ADMIN_NIP`, `BOOTSTRAP_ADMIN_NAME`
and `BOOTSTRAP_ADMIN_PASSWORD` on every start, so an old value in `.env` becomes the
administrator's password again and that account is activated as administrator. Set the
three values to what the administrator must have now, or leave
`BOOTSTRAP_ADMIN_PASSWORD` empty to keep the existing account exactly as it is.

```bash
cd /opt/ptp-kpu
# 1. create a backup in the app first
git pull
docker compose -f docker-compose.production.yml build
docker compose -f docker-compose.production.yml run --rm backend python upgrade_operations.py
docker compose -f docker-compose.production.yml up -d
```

**Health checks:** `docker compose -f docker-compose.production.yml ps` and
`curl http://127.0.0.1:8080/health/ready`. Logs:
`docker compose -f docker-compose.production.yml logs --tail 100 backend`.

## 7. Go-live checklist

- [ ] `.env` has new random secrets and is readable only by the server user
- [ ] The demo seeder was **not** used; only real accounts exist
- [ ] The AI model is downloaded (`/api/v1/ai/status` shows `"downloaded": true`)
- [ ] Staff PCs open `https://ptp-kpu.lan` without a certificate warning
- [ ] A test user from each department can log in and finish their main workflow
      (letter registration, archive upload, budget realisation, report)
- [ ] A backup was created, copied off the PC, and test-restored
- [ ] UPS connected; BIOS power-on-after-power-loss enabled; the PC survives a reboot test
