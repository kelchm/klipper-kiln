# The kiln controller: Klipper, its Linux-process MCU, Moonraker and Mainsail.
# Self-contained, so it can move to rpi-nixos: it assumes no particular host,
# secrets or network, only that `kiln.web.interface` is a trusted one.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.kiln;
  useModule = cfg.controller == "module";
  klipperPackage = pkgs.callPackage ../../packages/klipper.nix { } { extras = cfg.klippyExtras; };
  hostMcu = pkgs.callPackage ../../packages/klipper-mcu.nix { klipper = klipperPackage; };
  stateDir = "/var/lib/kiln";
  # kiln.cfg names this path in [mcu host].
  hostMcuTty = "/tmp/klipper_host_mcu";
  macroConfig = pkgs.callPackage ../../packages/macro-config.nix {
    source = ../../../config;
    gcodesDir = "${stateDir}/gcodes";
  };
  moduleConfig = pkgs.callPackage ../../packages/module-config.nix { inherit stateDir hostMcuTty; };
  # Store paths of their own, so that nginx's ETags change only with the files.
  webPage = builtins.path {
    name = "kiln-web";
    path = ../../../web;
  };
  starterPrograms = builtins.path {
    name = "kiln-starter-programs";
    path = ../../../programs;
  };
  # Whether a set of firewall rules lets the web page through.
  opensWeb =
    rules:
    lib.elem 80 rules.allowedTCPPorts
    || lib.any (range: range.from <= 80 && 80 <= range.to) rules.allowedTCPPortRanges;
in
{
  options.kiln = {
    controller = lib.mkOption {
      type = lib.types.enum [
        "macros"
        "module"
      ];
      default = "macros";
      description = ''
        What runs the firings: today's macros from `config/`, or the Python
        module from `kiln/` with its panel, web page and firing records.
      '';
    };
    release = lib.mkOption {
      type = lib.types.str;
      default = "dev";
      description = "The version the Python module shows and writes in its records.";
    };
    klipperConfig = lib.mkOption {
      type = lib.types.path;
      default = "${if useModule then moduleConfig else macroConfig}/printer.cfg";
      defaultText = lib.literalMD "the config of `kiln.controller`";
      description = "Klipper's main config file.";
    };
    klippyExtras = lib.mkOption {
      type = lib.types.attrsOf lib.types.path;
      default = { };
      example = lib.literalExpression ''{ "extra.py" = ./klippy/extra.py; }'';
      description = "Files or directories to add to klippy/extras when Klipper is built.";
    };
    web = {
      interface = lib.mkOption {
        type = lib.types.str;
        default = "wt0";
        description = "The only interface that may reach the web page. It has no login.";
      };
      hostNames = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [
          config.networking.hostName
          "${config.networking.hostName}.netbird.cloud"
        ];
        defaultText = lib.literalMD "the host name, bare and under `netbird.cloud`";
        description = "Names the web page answers to, besides IP addresses.";
      };
    };
    heatCheck = lib.mkOption {
      type = lib.types.package;
      readOnly = true;
      default = pkgs.callPackage ../../packages/kiln-heat-check.nix { };
      defaultText = lib.literalMD "`kiln-heat-check`";
      description = "Command that exits 0 only when heat is certainly off.";
    };
  };

  config = {
    kiln.klippyExtras = lib.mkIf useModule {
      kiln = pkgs.callPackage ../../packages/kiln-module.nix {
        source = ../../../kiln;
        inherit (cfg) release;
      };
    };

    # One service account, as on the Raspberry Pi OS install: Moonraker manages
    # the files Klippy reads.
    users.groups.klipper = { };
    users.users.klipper = {
      isSystemUser = true;
      group = "klipper";
      home = stateDir;
      extraGroups = [
        "dialout" # both USB boards
        "gpio" # MAX31856 chip select
        "spi" # /dev/spidev0.0
      ];
    };
    users.groups.gpio = { };
    users.groups.spi = { };
    systemd.tmpfiles.rules =
      map (dir: "d ${stateDir}${dir} 0755 klipper klipper - -") [
        ""
        "/config"
        "/gcodes"
        "/logs"
      ]
      ++ lib.optionals useModule [
        "d ${stateDir}/programs 0755 klipper klipper - -"
        # New files take the folder's group, so nginx can read the records.
        "d ${stateDir}/records 2750 klipper ${config.services.nginx.group} - -"
        # Mainsail edits what is under config/.
        "L ${stateDir}/config/programs - - - - ${stateDir}/programs"
      ]
      # Or the periodic /tmp cleanup removes the MCU's link after ten days.
      ++ [ "x ${hostMcuTty}" ];

    # The programs are the owner's to change, so only missing ones are copied. One
    # that was deleted leaves <id>.json.deleted behind, and must not come back.
    # A separate unit, so that a full or stuck card can't keep Klipper from starting.
    systemd.services.kiln-starter-programs = lib.mkIf useModule {
      description = "Copy the starter programs the kiln doesn't have";
      wantedBy = [ "klipper.service" ];
      before = [ "klipper.service" ];
      serviceConfig = {
        Type = "oneshot";
        User = "klipper";
        Group = "klipper";
        TimeoutStartSec = 30;
      };
      script = ''
        cd ${stateDir}/programs
        rm -f .starter.*  # left by a power cut
        for file in ${starterPrograms}/*.json; do
          name=''${file##*/}
          if [ -e "$name" ] || [ -e "$name.deleted" ]; then continue; fi
          # Linked in one step, once it is on the card. A power cut can't leave half a
          # program, and one that was saved meanwhile stays, as ln never overwrites.
          new=$(mktemp .starter.XXXXXX)
          cat "$file" > "$new"
          chmod 0644 "$new"
          sync "$new"
          if ln -T "$new" "$name"; then
            echo "copied $name"
          elif ! [ -e "$name" ]; then
            exit 1
          fi
          rm "$new"
        done
      '';
    };

    systemd.services.klipper-mcu = {
      description = "Klipper Linux-process MCU (thermocouple SPI)";
      wantedBy = [ "multi-user.target" ];
      before = [ "klipper.service" ];
      serviceConfig = {
        ExecStart = "${lib.getExe hostMcu} -r -I ${hostMcuTty}";
        User = "klipper";
        Group = "klipper";
        # -r asks for real-time scheduling and locks its memory.
        AmbientCapabilities = [ "CAP_SYS_NICE" ];
        LimitMEMLOCK = "infinity";
        OOMScoreAdjust = -999;
        Restart = "always";
        RestartSec = 5;
      };
    };

    services.klipper = {
      enable = true;
      package = klipperPackage;
      user = "klipper";
      group = "klipper";
      configFile = cfg.klipperConfig;
      configDir = "${stateDir}/config";
      # On the card, so a power cut leaves something to read. Klippy keeps 5 days.
      logFile = "${stateDir}/logs/klippy.log";
    };
    systemd.services.klipper = {
      # Never network.target: a firing must not depend on WiFi coming up.
      after = lib.mkForce [ "klipper-mcu.service" ];
      wants = [ "klipper-mcu.service" ];
      # Klippy cannot carry on without the host MCU, so restart them together.
      # The kiln stays off after any restart.
      partOf = [ "klipper-mcu.service" ];
      unitConfig = {
        StartLimitIntervalSec = 600;
        StartLimitBurst = 3;
      };
      serviceConfig = {
        Restart = "on-failure";
        RestartSec = 10;
        # The module's priority 99 would let Klippy starve the host MCU, at 49.
        CPUSchedulingPolicy = lib.mkForce "other";
        CPUSchedulingPriority = lib.mkForce 0;
      };
    };

    services.moonraker = {
      enable = true;
      user = "klipper";
      group = "klipper";
      inherit stateDir;
      address = "127.0.0.1";
      # No update_manager and no control of the OS: NixOS manages both.
      settings = {
        authorization = {
          force_logins = false;
          # nginx passes on the client's address. Only this Pi and NetBird's
          # ranges are trusted, so LAN clients would be refused here too.
          trusted_clients = [
            "127.0.0.1"
            "::1"
            "100.64.0.0/10"
            "fc00::/7"
          ];
        };
        file_manager.enable_object_processing = false;
        history = { };
      };
    };
    systemd.services.moonraker.after = lib.mkForce [ "klipper.service" ];

    services.mainsail = {
      enable = true;
      hostName = lib.head cfg.web.hostNames;
      nginx = {
        serverAliases = lib.tail cfg.web.hostNames ++ [
          "~^[0-9.]+$"
          "~^\\[[0-9a-f:]+\\]$"
        ];
        # The page has no login, so a website open in the same browser must not
        # be able to send it commands: refuse other sites' requests.
        extraConfig = ''
          client_max_body_size 50m;
          if ($kiln_foreign_origin) { return 403; }
        '';
        locations = lib.mkIf useModule {
          "= /kiln".return = "301 /kiln/";
          "/kiln/" = {
            alias = "${webPage}/";
            index = "index.html";
            extraConfig = "add_header Cache-Control no-cache;";
          };
          "= /kiln/index.html" = {
            alias = "${webPage}/index.html";
            extraConfig = "add_header Cache-Control no-store;";
          };
          # Plain files, so the logbook works with Klipper and Moonraker down.
          "/kiln/records/" = {
            alias = "${stateDir}/records/";
            extraConfig = ''
              add_header Cache-Control no-cache always;
              types {
                application/json json;
                application/jsonl jsonl;
              }
              gzip on;
              gzip_types application/json application/jsonl;
              gzip_vary on;
            '';
          };
        };
      };
    };
    services.nginx = {
      enable = true;
      recommendedProxySettings = true;
      commonHttpConfig = ''
        access_log off;
        map "$http_origin|$http_host" $kiln_foreign_origin {
          default 1;
          "~^\|" 0;
          "~^http://([^|]+)\|\1$" 0;
        }
      '';
      # Any other Host header, such as a name rebound to this address.
      virtualHosts."_" = {
        default = true;
        locations."/".return = "444";
      };
    };

    # The web page exists on NetBird only, and this firewall is all that keeps it
    # there: nginx listens on every interface. It cannot bind to NetBird's address,
    # which is unknown until enrollment, and it must start without a network.
    networking.firewall.enable = true;
    networking.firewall.interfaces.${cfg.web.interface}.allowedTCPPorts = [ 80 ];

    # Heavy SD card work can stall Klippy long enough to end a firing.
    systemd.services.nix-gc.serviceConfig.ExecCondition = lib.getExe cfg.heatCheck;
    systemd.services.fstrim.serviceConfig.ExecCondition = lib.getExe cfg.heatCheck;

    environment.systemPackages = [ cfg.heatCheck ];

    assertions = [
      {
        assertion =
          !lib.any
            (
              unit:
              lib.any (dep: lib.elem "network-online.target" config.systemd.services.${unit}.${dep}) [
                "after"
                "wants"
                "requires"
              ]
            )
            [
              "klipper"
              "klipper-mcu"
              "moonraker"
              "nginx"
            ];
        message = "The kiln's services must not wait for the network.";
      }
      {
        assertion =
          let
            firewall = config.networking.firewall;
          in
          firewall.enable
          # "default" holds the rules for every interface.
          && lib.attrNames (lib.filterAttrs (_: opensWeb) firewall.allInterfaces) == [ cfg.web.interface ]
          && lib.subtractLists [ "lo" cfg.web.interface ] firewall.trustedInterfaces == [ ];
        message = "The web page has no login. Open port 80 on kiln.web.interface only.";
      }
    ];
  };
}
