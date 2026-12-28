# Runs deploy.sh from one VM against another over real SSH, sudo, systemd and
# switch-to-configuration. Only `nix` is a fake: the systems to deploy are already
# on the kiln. deploy.nix covers more failures, with fakes.
{ pkgs, sops-nix }:
let
  keys = import (pkgs.path + "/nixos/tests/ssh-keys.nix") pkgs;
  fakeNix = pkgs.writeShellScriptBin "nix" ''
    if [ "$1" = build ]; then cat /tmp/new-system; fi
  '';
in
pkgs.testers.runNixOSTest {
  name = "kiln-deploy-vm";

  nodes.kiln = {
    imports = [
      sops-nix.nixosModules.sops
      ../modules/base.nix
      ../modules/secrets.nix
      ../modules/netbird.nix
      ../modules/roles/kiln.nix
    ];
    networking.hostName = "kiln";
    kiln.klipperConfig = pkgs.callPackage ./host-only.nix { };
    services.udev.extraRules = ''SUBSYSTEM=="gpio", KERNEL=="gpiochip*", GROUP="gpio", MODE="0660"'';
    users.users.kelchm.openssh.authorizedKeys.keys = [ keys.snakeOilEd25519PublicKey ];

    specialisation.good.configuration.environment.etc.deployed.text = "good";
    # Everything the kiln needs still runs, but activation exits nonzero.
    specialisation.bad.configuration.systemd.services.bad = {
      wantedBy = [ "multi-user.target" ];
      serviceConfig.Type = "oneshot";
      script = "exit 1";
    };
  };

  nodes.client.environment.systemPackages = [
    pkgs.git
    fakeNix
  ];

  testScript = ''
    start_all()
    client.wait_for_unit("multi-user.target")
    for unit in ["klipper-mcu", "klipper", "moonraker", "nginx", "netbird", "sshd"]:
        kiln.wait_for_unit(unit + ".service")
    kiln.wait_until_succeeds("kiln-heat-check", timeout=60)

    client.succeed(
        "mkdir -p -m 700 /root/.ssh",
        "install -m 600 ${keys.snakeOilEd25519PrivateKey} /root/.ssh/id_ed25519",
        "ssh-keyscan kiln > /root/.ssh/known_hosts",
        "mkdir -p /root/repo/nix/secrets && touch /root/repo/nix/secrets/kiln.yaml",
        "cp ${../deploy.sh} /root/repo/nix/deploy.sh",
        "git init -q /root/repo && git -C /root/repo add nix",
    )
    old = kiln.succeed("readlink -f /run/current-system").strip()
    timer = "kiln-deploy-rollback.timer"

    def deploy(name, *args):
        new = kiln.succeed(f"readlink -f {old}/specialisation/{name}").strip()
        client.succeed(f"echo {new} > /tmp/new-system")
        status, out = client.execute(f"bash /root/repo/nix/deploy.sh --build-local --host kelchm@kiln {' '.join(args)} 2>&1")
        print(out)
        return new, status, out

    def running(): return kiln.succeed("readlink -f /run/current-system").strip()
    def boot_default(): return kiln.succeed("readlink -f /nix/var/nix/profiles/system").strip()

    with subtest("a good system becomes the boot default"):
        good, status, out = deploy("good")
        assert status == 0, out
        assert running() == good and boot_default() == good
        kiln.succeed("grep -q good /etc/deployed")
        kiln.fail(f"systemctl is-active {timer}")

    with subtest("a failed activation is refused, though everything runs"):
        bad, status, out = deploy("bad")
        assert status == 1 and "switch-to-configuration test failed with exit" in out, out
        assert running() == bad and boot_default() == good
        kiln.succeed("systemctl is-active klipper klipper-mcu moonraker nginx netbird")
        # Still set after the activation reloaded systemd, and it does reboot.
        kiln.succeed(f"systemctl is-active {timer}")
        kiln.succeed("systemctl cat kiln-deploy-rollback.service | grep -E 'ExecStart=.*systemctl.* \"?reboot'")
        print(kiln.succeed("systemctl list-timers --no-pager kiln-deploy-rollback.timer"))

    with subtest("no second deploy while the timer is set, and SSH still works"):
        _, status, out = deploy("good")
        assert status == 1 and "already scheduled" in out, out
        client.succeed(f"ssh kelchm@kiln sudo systemctl stop {timer}")
        kiln.fail(f"systemctl is-active {timer}")
  '';
}
