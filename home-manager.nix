{ config, lib, pkgs, ... }:

let
  cfg = config.programs.hogs;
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
  };

  config = lib.mkIf cfg.enable {
    home.packages = [ cfg.package ];
    xdg.configFile."hogs/config.toml" = lib.mkIf (cfg.settings != { }) {
      source = toml.generate "hogs-config.toml" cfg.settings;
    };
  };
}
