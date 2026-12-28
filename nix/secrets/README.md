# Secrets

`kiln.yaml` goes here, encrypted with [sops](https://github.com/getsops/sops). **This repo is public: never commit it unencrypted**, and never write a real network name anywhere else in the repo. How to create it: [docs/nixos.md](../../docs/nixos.md#2-create-the-secrets).

Before encryption it looks like this:

```yaml
# One-off setup key, used once. See the NetBird section of docs/nixos.md.
netbird-setup-key: EXAMPLE-SETUP-KEY

# wpa_supplicant network blocks, one for each place the kiln goes.
# The highest priority in range wins.
wifi-networks: |
  network={
    ssid="example-home"
    psk="example-password"
    priority=10
  }
  network={
    ssid="example-studio"
    psk="another-example-password"
  }
```

Key names stay readable in the encrypted file; values, including network names, do not. Until the file exists, the host still builds, but without WiFi and unable to join NetBird. `nix/deploy.sh` refuses to deploy that.
