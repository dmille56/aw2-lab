{
  description = "Development environment for the AW2 emulator-backed platform";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  inputs.mgbaSource = {
    url = "github:mgba-emu/mgba/fd9dc5c2cbf234365068855851107e762fc6211b";
    flake = false;
  };

  outputs =
    {
      self,
      nixpkgs,
      mgbaSource,
    }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
      toolNames = [
        "bubblewrap"
        "lua"
        "pre-commit"
        "mypy"
        "nixfmt"
        "statix"
        "deadnix"
      ];
      environmentFor =
        system:
        let
          pkgs = import nixpkgs { inherit system; };
          pythonPackages = pkgs.python314Packages;
          mgba = import ./nix/mgba.nix { inherit pkgs mgbaSource; };
          clientPrototype = import ./nix/client-prototype.nix {
            inherit pkgs;
            inherit (clientChecks) dependencies;
          };
          runtimeDependencies = with pythonPackages; [
            fastapi
            httpx
            mcp
            pydantic
            uvicorn
          ];
          runtimePython = pkgs.python314.withPackages (_: runtimeDependencies);
          application = pythonPackages.buildPythonApplication {
            pname = "aw2-lab";
            version = "0.1.0";
            src = self;
            pyproject = true;
            build-system = [ pythonPackages.hatchling ];
            dependencies = runtimeDependencies;
            nativeBuildInputs = [ pkgs.makeWrapper ];
            postFixup = ''
              wrapProgram "$out/bin/aw2-lab" --set-default AW2_CLIENT_DIST ${clientPrototype.web}
            '';
            nativeCheckInputs = [ pythonPackages.pytestCheckHook ];
            pythonImportsCheck = [ "aw2_lab" ];
            meta.mainProgram = "aw2-lab";
          };
          tools = [
            application
            mgba
            pkgs.luaPackages.busted
            pkgs.luaPackages.luacheck
          ]
          ++ map (name: pkgs.${name}) toolNames;
          developmentPython = pkgs.python314.withPackages (
            _:
            runtimeDependencies
            ++ (with pythonPackages; [
              mypy
              pytest
              python-lsp-server
            ])
          );
          clientChecks = import ./nix/client-checks.nix {
            inherit pkgs;
            python = developmentPython;
          };
          devTools = [
            developmentPython
            pkgs.ruff
            clientChecks.tool
          ];
        in
        {
          inherit
            application
            tools
            devTools
            mgba
            clientPrototype
            clientChecks
            ;
          defaultPackage = pkgs.symlinkJoin {
            name = "aw2-lab-tools";
            paths = tools ++ [
              runtimePython
              clientPrototype
              clientChecks.tool
            ];
            meta.mainProgram = "aw2-lab";
          };
          devShell = pkgs.mkShell {
            packages = tools ++ devTools ++ [ clientPrototype ];
            shellHook = ''
              # Restore color support when the parent environment disables it.
              unset NO_COLOR
              # Prefer the complete environment over propagated bare Python interpreters.
              export PATH="${developmentPython}/bin:$PATH"
              export PYTHONPATH="$PWD/src''${PYTHONPATH:+:$PYTHONPATH}"
            '';
          };
          clientShell = pkgs.mkShell {
            nativeBuildInputs = [ pkgs.pkg-config ];
            buildInputs = [
              pkgs.gtk3
              pkgs.webkitgtk_4_1
              pkgs.librsvg
            ];
            packages = [
              pkgs.cargo
              pkgs.rustc
              pkgs.rustfmt
              pkgs.clippy
              clientChecks.tool
              pkgs.nodejs
              pkgs.typescript
            ];
            shellHook = ''
              unset NO_COLOR
            '';
          };
        };
      environments = forAllSystems environmentFor;
    in
    {
      packages = forAllSystems (
        system:
        let
          env = environments.${system};
        in
        {
          aw2-lab = env.application;
          inherit (env) mgba;
          client-prototype = env.clientPrototype;
          client-web = env.clientPrototype.web;
          check-client = env.clientChecks.tool;
          default = env.defaultPackage;
        }
      );

      devShells = forAllSystems (system: {
        default = environments.${system}.devShell;
        client = environments.${system}.clientShell;
      });
    };
}
