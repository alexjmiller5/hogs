{ config, lib, pkgs, ... }:

let
  cfg = config.programs.hogs;
  sw = cfg.sweep;
  toml = pkgs.formats.toml { };
in {
  options.programs.hogs = {
    enable = lib.mkEnableOption "the hogs disk usage CLI";
    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.callPackage ./package.nix { };
      description = "Hogs package to install.";
    };
    settings = lib.mkOption {
      type = toml.type;
      default = { };
      example.rules = [
        { verdict = "KEEP"; path = "~/Recordings"; note = "masters, no other copy"; }
      ];
      description = "Written to hogs/config.toml. Its rules come before the built-in ones.";
    };
    sweep = {
      enable = lib.mkEnableOption "a daily launchd run of hogs-sweep (stale Chrome signing clones and Xcode DerivedData)";
      chromeIdleHours = lib.mkOption {
        type = lib.types.ints.positive;
        default = 24;
        description = "Minimum idle hours before removing a Chrome signing clone.";
      };
      derivedDataMaxAgeDays = lib.mkOption {
        type = lib.types.ints.positive;
        default = 14;
        description = "Remove a DerivedData entry once nothing in it changed for this many days.";
      };
      commandTimeoutSeconds = lib.mkOption {
        type = lib.types.ints.positive;
        default = 30;
        description = "Maximum wait per external inventory or supported prune command.";
      };
      workingTargetGiB = lib.mkOption {
        type = lib.types.ints.positive;
        default = 25;
        description = "Free-space planning target reported in logs; never widens cleanup scope.";
      };
      pruneUvCache = lib.mkEnableOption "a supported uv cache prune (without --force) on each run";
    };
  };

  config = lib.mkIf cfg.enable {
    home.packages = [ cfg.package ];
    xdg.configFile."hogs/config.toml" = lib.mkIf (cfg.settings != { }) {
      source = toml.generate "hogs-config.toml" cfg.settings;
    };
    launchd.agents.hogs-sweep = lib.mkIf sw.enable {
      enable = true;
      config = {
        ProgramArguments = [
          "${cfg.package}/bin/hogs-sweep"
          "--chrome-hours" (toString sw.chromeIdleHours)
          "--derived-data-days" (toString sw.derivedDataMaxAgeDays)
          "--command-timeout" (toString sw.commandTimeoutSeconds)
          "--working-target-gib" (toString sw.workingTargetGiB)
        ] ++ lib.optional sw.pruneUvCache "--prune-uv-cache";
        EnvironmentVariables.PATH = lib.concatStringsSep ":" (
          lib.optional sw.pruneUvCache (lib.makeBinPath [ pkgs.uv ])
          ++ [ "/usr/bin" "/bin" "/usr/sbin" "/sbin" ]
        );
        StartCalendarInterval = [ { Hour = 4; Minute = 30; } ];
        ProcessType = "Background";
        StandardOutPath = "${config.home.homeDirectory}/Library/Logs/hogs-sweep.log";
        StandardErrorPath = "${config.home.homeDirectory}/Library/Logs/hogs-sweep.log";
      };
    };
  };
}
