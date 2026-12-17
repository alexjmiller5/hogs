{ lib, python3, writeShellApplication }:

writeShellApplication {
  name = "hogs";
  text = ''
    exec ${lib.getExe python3} ${./scripts/hogs.py} "$@"
  '';
  meta = {
    description = "Shows what fills a Mac's disk and cleans what is safe to remove";
    license = lib.licenses.mit;
    platforms = lib.platforms.darwin;
    mainProgram = "hogs";
  };
}
