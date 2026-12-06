# Installing the meta-tronome CA — transparent-HTTPS onboarding

How to trust the meta-tronome CA so clients accept the TLS certificates the
proxy presents in **transparent HTTPS (MITM)** mode. This is the onboarding path for adopting the dedicated network stack (design §5). For the mode setup (reverse / transparent / forward / HA) and the docker-only network stack (resolver + shared CA + combined bundle), see [docs/modes.md](modes.md).

> **When this applies:** only transparent-HTTPS (CA/MITM) mode
> (`METATRONE_TRANSPARENT=1`). The default **reverse** mode is CA-free — the
> proxy owns upstream TLS and the client↔proxy hop is plain HTTP, so **no CA
> is needed**. See the adoption tiers in the design doc.

## What the CA is

- On first start, meta-tronome generates a **local CA** (`ca.crt` / `ca.key`)
  in `METATRONE_TRANSPARENT_CA_DIR` (default `/data/transparent-ca`) and issues
  a per-host leaf cert signed by it for each routed hostname.
- Clients must **trust `ca.crt`** or they will reject the intercepted cert.
- **`ca.key` is a trust anchor** — anyone holding it can impersonate the routed
  hosts while transparent mode is on. Protect it like a private key.
- Persist the CA dir as a volume so the CA/cert survives restarts (the CA is generated once; leaf certs are rebuilt per start).
- **Shared across a pair:** in a primary + standby deployment the CA lives in one persisted dir/volume and both instances load it, so leaf certs validate against a single trusted CA.
- **Combined bundle:** for clients that also make non-metadata calls (Lidarr, Spotify, GitHub), point them at a bundle containing the meta-tronome CA **plus your existing roots** so those keep working un-intercepted (see [docs/modes.md](modes.md)).

## Quick guide: I want to… → do this

| I want to… | Do this |
|---|---|
| Trust the CA on a Linux host | Copy `ca.crt` into the distro trust store (below) or point `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` at it. |
| Trust the CA on macOS | Add `ca.crt` to the System keychain and set it to "Always Trust" (or `security add-trusted-cert`, below). |
| Trust the CA on Windows | Import `ca.crt` into **Local Machine → Trusted Root** (admin) or set `SSL_CERT_FILE`/`REQUESTS_CA_BUNDLE`. |
| Trust the CA inside a container | Mount the CA dir and point the app at `ca.crt` (`SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE`) or add it to the image's trust store. |
| Un-install / undo | Remove the CA from the store and, if it may have leaked, regenerate the CA (see Rotation & revocation). |
| Just verify it works | After trusting, a request through the proxy should not warn; see Verification. |

## Per-runtime trust (host)

The CA cert is `ca.crt` in `METATRONE_TRANSPARENT_CA_DIR`. Install it with the
distro's mechanism (admin/root required).

**Debian / Ubuntu**
```bash
sudo cp /data/transparent-ca/ca.crt /usr/local/share/ca-certificates/meta-tronome-ca.crt
sudo update-ca-certificates
```

**RHEL / Fedora / CentOS**
```bash
sudo cp /data/transparent-ca/ca.crt /etc/pki/ca-trust/source/anchors/meta-tronome-ca.crt
sudo update-ca-trust extract
```

**Arch**
```bash
sudo install -m 644 /data/transparent-ca/ca.crt /etc/ca-certificates/trust-source/anchors/meta-tronome-ca.crt
sudo trust extract-compat
```

**macOS** (System keychain, "Always Trust")
```bash
sudo security add-trusted-cert -d -r trustRoot \
  -k /Library/Keychains/System.keychain /data/transparent-ca/ca.crt
```

**Windows** (Local Machine → Trusted Root, admin)
```powershell
Import-Certificate -FilePath C:\path\to\ca.crt -CertStoreLocation Cert:\LocalMachine\Root
# or: certutil -addstore -f Root C:\path\to\ca.crt
```

Prefer an env var over a system-store change when the app supports it — it is
per-process and easier to revert (see Per-app below).

## Containers

The CA must reach the **client's** trust store, not just the proxy's. Options:

1. **Mount + env var (simplest for Linux/BSD clients):**
   ```yaml
   volumes:
     - /data/transparent-ca:/ca:ro
   environment:
     - SSL_CERT_FILE=/ca/ca.crt
     - REQUESTS_CA_BUNDLE=/ca/ca.crt   # Python requests/urllib3
   ```
   (`SSL_CERT_FILE` is honored by OpenSSL/libcurl-based stacks; `REQUESTS_CA_BUNDLE`
   by Python `requests`.) Set the vars for the client container, not the proxy.
2. **Add to the image's trust store** at build time (`COPY ca.crt` + the
   distro's `update-ca-certificates`), if the image is rebuilt with the CA.
3. **Custom CA bundle:** append `ca.crt` to the app's bundle (e.g. certifi
   `cacert.pem`) and point the app at it. Note some runtimes bundle their own
   roots and ignore the system store (see Per-app).

The CA dir must be the **same persisted CA** the proxy uses (mounted from the
same volume), otherwise the leaf certs won't validate against the client's CA.

## Per-app / language notes

- **Python (`requests`/urllib3):** `REQUESTS_CA_BUNDLE` or `SSL_CERT_FILE`, or
  `verify='/ca/ca.crt'` per call. certifi-only apps need the bundle appended.
- **curl / wget:** `CURL_CA_BUNDLE` / `SSL_CERT_FILE` (curl uses the latter on
  many builds) or `--cacert /ca/ca.crt`.
- **Node.js:** `NODE_EXTRA_CA_CERTS=/ca/ca.crt` (Node 18+).
- **Go:** uses the system pool; set `SSL_CERT_FILE`/`SSL_CERT_DIR` or build the
  pool to include the CA.
- **Java:** import into the `cacerts` truststore (`keytool -importcert -trustcacerts
  -alias meta-tronome -file ca.crt -keystore cacerts -storepass changeit`).
- **.NET:** uses the OS store on Windows/macOS (so the per-runtime steps above);
  on Linux it honors `SSL_CERT_FILE`/system store depending on version.

## "What you're choosing" callouts

- **The CA is a trust anchor.** It lets the proxy present valid certs for the
  routed hostnames, but `ca.key` can intercept those hosts while transparent is
  on — protect it and scope transparent routing to opted-in apps only.
- **Not a bypass for pinning.** Certificate-pinning / hardcoded endpoints will
  not transparently work; they need their own trust config.
- **Transparency is scoped.** Only opted-in apps on the dedicated network are
  affected; there are no global redirects.
- **Single point of failure.** Transparent mode depends on the proxy being up;
  see the design's HA/fallback discussion.

## Limitations

- Only helps clients that actually use the system/custom trust store. Apps that
  bundle their own roots and ignore the OS store must be given the bundle.
- Forward-proxy HTTPS without MITM is a **tunnel** (no body cache) — the CA only
  matters for transparent MITM.
- "No CA" ≠ "zero config" for HTTPS metadata: no-CA full caching means the app
  must use meta-tronome as its metadata endpoint (reverse mode). Zero-config
  transparency means MITM + CA.
- CA rotation/revocation is manual (below).

## Verification

After trusting, a request that the proxy intercepts should succeed without a
certificate warning. Quick check (host, replace host with a routed one):
```bash
curl -v --cacert /data/transparent-ca/ca.crt https://<routed-host>/... 
```
A `200`/expected response with no cert error means the CA is trusted and the
proxy is serving the intercepted cert.

## CA protection, persistence, rotation & revocation

- **Protect `ca.key`.** It can sign certs for the routed hosts. Keep the CA dir
  on a trusted volume with restricted permissions; it is a trust anchor.
- **Persist the CA dir** (volume/bind) so restarts reuse the same CA — otherwise
  a new CA is generated and every client must re-trust it.
- **Rotate leaves (normal):** leaves are rebuilt per start from the same CA; no
  client action needed.
- **Rotate the CA (rare/planned):** generate a new CA, deploy it, distribute the
  new `ca.crt` to all clients, restart clients, then retire the old CA. Coordinate
  so no client is left trusting only the retired CA.
- **Revoke (compromise):** treat `ca.key` as compromised — generate a new CA,
  distrust/remove the old `ca.crt` everywhere, redeploy. There is no per-leaf
  revocation list; the CA is the unit of trust, so replacing the CA is the
  revocation mechanism.