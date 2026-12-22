{
  description = "tix: local index of Claude, Codex, Antigravity and ChatGPT transcripts";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAll (pkgs: rec {
        tix = pkgs.python314Packages.buildPythonApplication {
          pname = "tix";
          version = "0.1.0+${self.shortRev or "dirty"}";
          pyproject = true;
          src = self;
          build-system = [ pkgs.python314Packages.uv-build ];
          # The index, raw exports and plans.json live in the checkout's data/
          # (untracked, private); every path already defaults to $HOME, and
          # plans.json is the one read relative to the source tree.
          # Ingest masks key material with gitleaks and refuses to write without it.
          makeWrapperArgs = [
            "--prefix" "PATH" ":" "${pkgs.gitleaks}/bin"
            "--run"
            ''export TIX_PLANS="''${TIX_PLANS:-$HOME/code/transcript-index/data/plans.json}"''
          ];
          # Tests need private fixtures and the vault; run them with uv in the checkout.
          doCheck = false;
          pythonImportsCheck = [ "tix.cli" ];
          meta.mainProgram = "tix";
        };
        # The server alone, for a cluster: nix build .#image, then load the tarball. Expects a
        # writable /data, and TIX_READ_TOKEN / TIX_PUSH_TOKEN from a secret.
        image = pkgs.dockerTools.buildLayeredImage {
          name = "tix";
          tag = self.shortRev or "dirty";
          contents = [ tix ];
          extraCommands = "mkdir -p tmp data && chmod 1777 tmp";
          config = {
            User = "10001:10001";
            Env = [ "HOME=/tmp" "TIX_DB=/data/tix.db" "PYTHONUNBUFFERED=1" ];
            Entrypoint = [ "/bin/tix" "serve" "--host" "0.0.0.0" "--port" "8765" ];
            ExposedPorts."8765/tcp" = { };
          };
        };
        # Ships the index between hosts (./pull); deploy links it beside tix.
        sqlite-rsync = pkgs.sqlite-rsync;
        default = tix;
      });
    };
}
