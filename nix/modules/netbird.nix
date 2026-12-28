# The kiln is its own NetBird peer. As on the GLKVM appliance, it does not use
# NetBird's DNS.
{ config, lib, ... }:
let
  client = config.services.netbird.clients.default;
in
{
  services.netbird = {
    enable = true; # interface wt0, unit netbird.service
    clients.default.config = {
      DisableDNS = true;
      ServerSSHAllowed = false;
    };
  };

  sops.secrets = lib.mkIf (config.kiln.secretsFile != null) { netbird-setup-key = { }; };

  # Joins once with the one-off key. `netbird up` waits for a network itself, and
  # systemd retries if it gives up. The stock module's login unit gives up after
  # one failure, and once joined it polls every second while the kiln is offline.
  systemd.services.netbird-enroll = lib.mkIf (config.kiln.secretsFile != null) {
    description = "Join NetBird with the one-off setup key";
    wantedBy = [ "multi-user.target" ];
    after = [
      "netbird.service"
      "sops-install-secrets.service"
    ];
    wants = [
      "netbird.service"
      "sops-install-secrets.service"
    ];
    unitConfig = {
      ConditionPathExists = "!/var/lib/netbird/enrolled";
      StartLimitIntervalSec = 0;
    };
    serviceConfig = {
      # Not oneshot: a retry loop must not hold up boot or a deploy.
      Type = "exec";
      LoadCredential = [ "setup-key:${config.sops.secrets.netbird-setup-key.path}" ];
      Restart = "on-failure";
      RestartSec = 30;
    };
    environment.HOME = "/root"; # where the client keeps its profile
    script = ''
      ${lib.getExe client.wrapper} up --setup-key-file "$CREDENTIALS_DIRECTORY/setup-key"
      touch /var/lib/netbird/enrolled
    '';
  };
}
