{ lib, python3, writeShellApplication, symlinkJoin }:

let
  script = name: file: writeShellApplication {
    inherit name;
    text = ''
      exec ${lib.getExe python3} ${file} "$@"
    '';
  };
in
symlinkJoin {
  name = "hogs";
  paths = [
    (script "hogs" ./scripts/hogs.py)
    (script "hogs-sweep" ./scripts/sweep.py)
  ];
  meta = {
    description = "Shows what fills a Mac's disk and cleans what is safe to remove";
    license = lib.licenses.mit;
    platforms = lib.platforms.darwin;
    mainProgram = "hogs";
  };
}
