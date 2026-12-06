"""Offline install bundle for an air-gapped site: every container image + compose + realm + installer + edge agent,
with SHA-256 sums, so the target machine needs Docker and nothing from the internet.

    python deploy/bundle.py [OUT_DIR] [--images a,b] [--dry-run]

Carry OUT_DIR plus the customer's redline.lic (deploy/licence.py issue) on approved media; on the target:
`sh install.sh` (verifies every file, loads images, generates secrets on first install, installs licence, starts)."""

import hashlib
import json
import pathlib
import shutil
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
IMAGES = ["postgres:16", "quay.io/keycloak/keycloak:26.0", "clickhouse/clickhouse-server:24.8",
          "cgr.dev/chainguard/minio:latest", "redis:7", "redline-api:latest", "redline-worker:latest",
          "redline-live:latest", "redline-web:latest", "redline-edge:latest"]

INSTALL = r"""#!/bin/sh
# REDline offline installer: verify → load images → secrets (first install only) → start → wait healthy.
set -eu
cd "$(dirname "$0")"
echo "== verifying bundle (SHA-256)"
sha256sum -c SHA256SUMS
echo "== checking encryption at rest (Postgres, ClickHouse and MinIO volumes live under the Docker root)"
droot=$(docker info -f '{{.DockerRootDir}}')
# the top mount wins when mounts are stacked; bind mounts print as /dev/x[/subdir]
dev=$(findmnt -no SOURCE --target "$droot" 2>/dev/null | tail -n 1 | sed 's/\[.*//' || true)
if [ -n "$dev" ] && lsblk -s -no TYPE "$dev" 2>/dev/null | grep -q crypt; then
  echo "   $droot is on an encrypted (LUKS/dm-crypt) volume"
elif [ "${REDLINE_ALLOW_UNENCRYPTED:-0}" = "1" ]; then
  echo "   WARNING: $droot is NOT on an encrypted volume (REDLINE_ALLOW_UNENCRYPTED=1 set)" >&2
else
  echo "   $droot is not on an encrypted volume. Put the Docker root on LUKS (see docs/guides/admin/install-operate.md)," >&2
  echo "   or re-run with REDLINE_ALLOW_UNENCRYPTED=1 for a lab install that holds no controlled data." >&2
  exit 1
fi
echo "== loading container images"
docker load -i images.tar
if [ ! -f .env ]; then
  echo "== first install: generating secrets into .env (keep it safe, never commit it)"
  rnd() { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
  host=$(hostname -f 2>/dev/null || hostname)
  cat > .env <<EOF
POSTGRES_PASSWORD=$(rnd)
KEYCLOAK_ADMIN_PASSWORD=$(rnd)
MINIO_ROOT_USER=redline
MINIO_ROOT_PASSWORD=$(rnd)
CLICKHOUSE_PASSWORD=$(rnd)
KEYCLOAK_API_CLIENT_SECRET=$(rnd)
MINIO_KMS_SECRET_KEY=redline-key:$(head -c 32 /dev/urandom | base64)
PUBLIC_URL=https://$host:3443
TLS_HOSTNAME=$host
TLS_REDIRECT=1
DEV_ORIGIN_HTTP=https://$host:3443
DEV_ORIGIN_HTTPS=https://$host:3443
DEV_ORIGIN_VITE=https://$host:3443
EOF
  echo "   MINIO_KMS_SECRET_KEY encrypts every raw file: back up .env separately from the data, or the files are lost"
  chmod 600 .env
fi
if [ -f redline.lic ]; then
  { grep -v '^REDLINE_LICENSE=' .env || true; echo "REDLINE_LICENSE=$(tr -d ' \r\n' < redline.lic)"; } > .env.new
  chmod 600 .env.new && mv .env.new .env
  echo "== licence installed from redline.lic"
elif ! grep -q '^REDLINE_LICENSE=.' .env; then
  echo "no licence: copy the redline.lic your vendor gave you next to install.sh, then re-run" >&2; exit 1
fi
echo "== starting"
docker compose -p redline -f docker-compose.yml up -d --no-build
for i in $(seq 1 150); do
  # API ready AND sign-in ready (Keycloak imports the realm after the API is already up)
  if docker compose -p redline exec -T api python -c "import urllib.request as u;u.urlopen('http://localhost:8000/health/ready');u.urlopen('http://keycloak:8080/realms/redline/.well-known/openid-configuration')" 2>/dev/null; then
    echo "== REDline is up: $(grep ^PUBLIC_URL= .env | cut -d= -f2-)  (edge agent binary: ./redline-edge)"
    echo "   TLS uses a self-signed certificate until you replace tls.crt/tls.key in the redline_tls volume"; exit 0
  fi
  sleep 2
done
docker compose -p redline ps -a >&2; docker compose -p redline logs --tail 25 keycloak api >&2
echo "stack did not become ready in 5 min (above: container states, last Keycloak and API log lines)" >&2; exit 1
"""


def sha(p: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while b := f.read(1 << 20):
            h.update(b)
    return h.hexdigest()


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dry = "--dry-run" in sys.argv
    images = IMAGES
    if "--images" in sys.argv:
        images = sys.argv[sys.argv.index("--images") + 1].split(",")
        args = [a for a in args if a != sys.argv[sys.argv.index("--images") + 1]]
    out = pathlib.Path(args[0] if args else HERE.parent / "dist" / f"redline-offline-{time.strftime('%Y%m%d')}")
    sizes = {}
    for img in images:
        r = subprocess.run(["docker", "image", "inspect", img, "--format", "{{.Size}}"], capture_output=True, text=True)
        if r.returncode:
            sys.exit(f"image {img} is not on this machine: build or pull it first")
        sizes[img] = int(r.stdout.strip())
    print(json.dumps({"images": {k: f"{v / 1e6:.0f} MB" for k, v in sizes.items()},
                      "uncompressed_total_mb": round(sum(sizes.values()) / 1e6)}))
    if dry:
        return
    out.mkdir(parents=True, exist_ok=True)
    subprocess.run(["docker", "save", "-o", str(out / "images.tar"), *images], check=True)  # shared layers stored once
    for f in ("docker-compose.yml", "backup.py", "kc.py"):
        shutil.copy(HERE / f, out / f)
    shutil.copytree(HERE / "keycloak", out / "keycloak", dirs_exist_ok=True)
    shutil.copytree(HERE / "clickhouse", out / "clickhouse", dirs_exist_ok=True)
    if (HERE / "postgres").exists():
        shutil.copytree(HERE / "postgres", out / "postgres", dirs_exist_ok=True)
    compose = (out / "docker-compose.yml").read_text(encoding="utf-8")
    for svc in ("api", "worker", "live"):  # no source on site: run the shipped images
        compose = compose.replace("    build: ../api", f"    image: redline-{svc}:latest", 1)
    compose = compose.replace("    build: ../web", "    image: redline-web:latest")
    (out / "docker-compose.yml").write_text(compose, encoding="utf-8")
    (out / "install.sh").write_text(INSTALL, encoding="utf-8", newline="\n")
    if "redline-edge:latest" in images:
        cid = subprocess.run(["docker", "create", "redline-edge:latest"], capture_output=True, text=True, check=True).stdout.strip()
        subprocess.run(["docker", "cp", f"{cid}:/usr/local/bin/redline-edge", str(out / "redline-edge")], check=True)
        subprocess.run(["docker", "rm", cid], capture_output=True)
    files = sorted(p for p in out.rglob("*") if p.is_file() and p.name != "SHA256SUMS")
    (out / "SHA256SUMS").write_text("".join(f"{sha(p)}  {p.relative_to(out).as_posix()}\n" for p in files),
                                   encoding="utf-8", newline="\n")
    print(json.dumps({"bundle": str(out), "files": len(files) + 1,
                      "bytes": sum(p.stat().st_size for p in out.rglob("*") if p.is_file())}))


if __name__ == "__main__":
    main()
