{
  description = "talos os & kube workspace";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    utils.url = "github:numtide/flake-utils";
  };

  outputs =
    {
      self,
      nixpkgs,
      utils,
    }:
    utils.lib.eachDefaultSystem (
      system:
      let
        pkgs = import nixpkgs { inherit system; };
      in
      {
        devShells.default = pkgs.mkShell {
          buildInputs = with pkgs; [
            uv
            talosctl
            kubectl
            k9s
            fluxcd
            kubeseal # sealed-secrets
            kubernetes-helm
            openssl
            jq

            sops
            age
          ];

          shellHook = ''
            export TALOSCONFIG=$(pwd)/gen/talosconfig
            export KUBECONFIG=$(pwd)/gen/kubeconfig

            chmod u+x ./scripts/gen-secrets.sh
            chmod u+x ./scripts/gen-configs.sh

            # alias gen-secrets="./scripts/gen-secrets.sh"
            # alias gen-configs="./scripts/gen-configs.sh"
            # alias gen-node-configs="uv run python ./scripts/gen_node_configs.py"
            # alias validate-kube="uv run python ./scripts/validate_kube.py"
          '';
        };
      }
    );
}
