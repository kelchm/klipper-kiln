# A throwaway key and secrets in the real file's shape, made at build time.
{
  runCommand,
  age,
  sops,
}:
runCommand "test-secrets"
  {
    nativeBuildInputs = [
      age
      sops
    ];
  }
  ''
    mkdir $out
    age-keygen -o $out/key
    cat > plain.yaml <<'YAML'
    netbird-setup-key: not-a-real-key
    wifi-networks: |
      network={
        ssid="example-home"
        psk="example-password"
      }
      network={
        ssid="example-studio"
        psk="example-password-2"
      }
    YAML
    sops encrypt --age "$(age-keygen -y $out/key)" plain.yaml > $out/kiln.yaml
  ''
