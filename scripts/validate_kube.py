#!/usr/bin/env python3
"""Validate the Kubernetes manifests in this repository.

Stages:
  1. kubeconform on the raw YAML files
  2. kubeconform on every `kustomize build` result
  3. kubeconform on every `flux build ks` result (same rendering as the Flux controller)
  4. semantic checks on the flux build results, covering what a JSON schema cannot:
     - core/v1 port protocol enums (Service and container ports: TCP, UDP, SCTP)
     - Gateway API route <-> listener consistency
       - the Gateway and listener referenced by parentRef exist
       - route kind is compatible with the listener protocol
         (HTTPRoute -> HTTP/HTTPS, TCPRoute -> TCP, ...)
       - the route namespace is allowed by the listener allowedRoutes (spec default is Same)
       - the backendRef Service and its port exist
     - Secret reference resolution
       (env / envFrom / volume -> key exists in a Secret or SealedSecret)

usage: validate_kube.py [-v] [repo-root]
  -v, --verbose   print every kubeconform result, including passed resources

environment overrides:
  KUBECONFORM, KUSTOMIZE, FLUX   binary paths
  KUBECONFORM_CACHE              schema cache directory (default: ~/.cache/kubeconform)

exit code: 0 when everything passes, 1 when any problem is found, 2 on usage errors
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
import yaml
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

KUBECONFORM_BIN = os.environ.get("KUBECONFORM", "kubeconform")
KUSTOMIZE_BIN = os.environ.get("KUSTOMIZE", "kustomize")
FLUX_BIN = os.environ.get("FLUX", "flux")
KUBECONFORM_CACHE = Path(
    os.environ.get("KUBECONFORM_CACHE", Path.home() / ".cache" / "kubeconform")
)

CRD_SCHEMA_LOCATION = (
    "https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/"
    "{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
)

# Directories never scanned for manifests
EXCLUDED_DIRECTORIES = {".git", ".venv"}

KIND_LINE_PATTERN = re.compile(r"^\s*kind:", re.MULTILINE)
KUBECONFORM_SUMMARY_PATTERN = re.compile(
    r"Valid: (\d+), Invalid: (\d+), Errors: (\d+), Skipped: (\d+)"
)

RENDER_ERROR_MAX_LINES = 3
RENDER_ERROR_MAX_WIDTH = 300

PORT_PROTOCOLS = {"TCP", "UDP", "SCTP"}
ROUTE_LISTENER_PROTOCOLS = {
    "HTTPRoute": {"HTTP", "HTTPS"},
    "GRPCRoute": {"HTTP", "HTTPS"},
    "TLSRoute": {"TLS"},
    "TCPRoute": {"TCP"},
    "UDPRoute": {"UDP"},
}
WORKLOAD_KINDS = {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"}
SECRET_KINDS = {"Secret", "SealedSecret"}


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def print_banner(title: str) -> None:
    print(f"\n================\n{title}\n================\n")


def is_command_available(command: str) -> bool:
    return shutil.which(command) is not None


def is_excluded(path: Path) -> bool:
    return any(part in EXCLUDED_DIRECTORIES for part in path.parts)


# ---------------------------------------------------------------------------
# kubeconform stages
# ---------------------------------------------------------------------------


@dataclass
class StageResult:
    item_count: int = 0
    valid: int = 0
    invalid: int = 0
    errors: int = 0
    skipped: int = 0
    problems: list[str] = field(default_factory=list)

    def add_kubeconform_output(self, output: str, problem_prefix: str = "") -> None:
        """Collect the counts and the non-passing lines of one kubeconform run."""
        for line in output.splitlines():
            summary_match = KUBECONFORM_SUMMARY_PATTERN.search(line)
            if summary_match:
                valid, invalid, errors, skipped = map(int, summary_match.groups())
                self.valid += valid
                self.invalid += invalid
                self.errors += errors
                self.skipped += skipped
                continue

            is_passed_line = line.endswith(" is valid") or line.endswith(" skipped")
            if line and not is_passed_line:
                self.problems.append(problem_prefix + line)

    def add_render_failure(self, header: str, error_output: str) -> None:
        self.problems.append(f"RENDER FAIL {header}")
        for line in error_output.splitlines()[:RENDER_ERROR_MAX_LINES]:
            self.problems.append(line[:RENDER_ERROR_MAX_WIDTH])
        self.errors += 1


def run_kubeconform(
    files: list[Path] | None = None,
    manifest_text: str | None = None,
) -> str:
    """Run kubeconform on files, or on manifest_text through stdin when files is None."""
    KUBECONFORM_CACHE.mkdir(parents=True, exist_ok=True)
    command = [
        KUBECONFORM_BIN,
        "-strict",
        "-verbose",
        "-summary",
        "-ignore-missing-schemas",
        "-cache", str(KUBECONFORM_CACHE),
        "-schema-location", "default",
        "-schema-location", CRD_SCHEMA_LOCATION,
    ]
    command += [str(file) for file in files or []]

    completed = subprocess.run(
        command,
        input=manifest_text,
        capture_output=True,
        text=True,
    )
    return completed.stdout + completed.stderr


def print_stage_result(result: StageResult, label: str, elapsed_seconds: int, verbose: bool) -> None:
    if result.problems and not verbose:
        print("\n".join(result.problems))

    print(
        f"-- {label}: {result.item_count} items -> "
        f"Valid {result.valid}, Invalid {result.invalid}, "
        f"Errors {result.errors}, Skipped {result.skipped} "
        f"({elapsed_seconds}s)"
    )


def find_manifest_files() -> list[Path]:
    manifest_files = []
    for path in sorted(Path(".").rglob("*.yaml")):
        if is_excluded(path):
            continue
        if KIND_LINE_PATTERN.search(path.read_text(errors="replace")):
            manifest_files.append(path)
    return manifest_files


def validate_raw_files(verbose: bool) -> StageResult | None:
    print_banner("kubeconform stage (raw files)")
    if not is_command_available(KUBECONFORM_BIN):
        print(f"SKIP: {KUBECONFORM_BIN} not found")
        return None

    manifest_files = find_manifest_files()
    if not manifest_files:
        print("No manifests to validate")
        return None

    started_at = time.monotonic()
    result = StageResult(item_count=len(manifest_files))

    output = run_kubeconform(files=manifest_files)
    if verbose:
        print(output, end="")
    result.add_kubeconform_output(output)

    print_stage_result(result, "raw yaml", int(time.monotonic() - started_at), verbose)
    return result


def validate_kustomize_builds(verbose: bool) -> StageResult | None:
    print_banner("kustomize stage (rendering result)")
    if not is_command_available(KUSTOMIZE_BIN) or not is_command_available(KUBECONFORM_BIN):
        print(f"SKIP: {KUSTOMIZE_BIN} or {KUBECONFORM_BIN} not found")
        return None

    kustomization_directories = sorted(
        path.parent
        for path in Path(".").rglob("kustomization.yaml")
        if not is_excluded(path)
    )

    started_at = time.monotonic()
    result = StageResult(item_count=len(kustomization_directories))

    for directory in kustomization_directories:
        build = subprocess.run(
            [KUSTOMIZE_BIN, "build", str(directory)],
            capture_output=True,
            text=True,
        )
        if build.returncode != 0:
            result.add_render_failure(str(directory), build.stderr)
            continue

        output = run_kubeconform(manifest_text=build.stdout)
        if verbose:
            print(f"\n-- kustomize build {directory}")
            print(output, end="")
        result.add_kubeconform_output(output, problem_prefix=f"{directory}: ")

    print_stage_result(result, "kustomize", int(time.monotonic() - started_at), verbose)
    return result


def read_flux_kustomization(path: Path) -> tuple[str | None, str | None]:
    """Return (metadata.name, spec.path) of the first Flux Kustomization in the file."""
    for document in yaml.safe_load_all(path.read_text()):
        if isinstance(document, dict) and document.get("kind") == "Kustomization":
            name = (document.get("metadata") or {}).get("name")
            source_path = (document.get("spec") or {}).get("path")
            return name, source_path
    return None, None


def validate_flux_builds(verbose: bool) -> tuple[StageResult | None, dict[str, str]]:
    """Returns the stage result and the rendered manifests keyed by Kustomization name."""
    print_banner("flux build stage (Controller equal rendering)")
    if not is_command_available(FLUX_BIN) or not is_command_available(KUBECONFORM_BIN):
        print(f"SKIP: {FLUX_BIN} or {KUBECONFORM_BIN} not found")
        return None, {}

    flux_kustomization_files = sorted(
        path
        for path in Path("clusters").rglob("*.yaml")
        if "flux-system" not in path.parts
    )

    started_at = time.monotonic()
    result = StageResult(item_count=len(flux_kustomization_files))
    rendered_manifests: dict[str, str] = {}

    for kustomization_file in flux_kustomization_files:
        name, source_path = read_flux_kustomization(kustomization_file)
        if name is None or source_path is None:
            result.add_render_failure(
                str(kustomization_file),
                "no Flux Kustomization with metadata.name and spec.path found",
            )
            continue

        build = subprocess.run(
            [
                FLUX_BIN, "build", "ks", name,
                "--path", source_path,
                "--kustomization-file", str(kustomization_file),
                "--dry-run",
            ],
            capture_output=True,
            text=True,
        )
        if build.returncode != 0:
            result.add_render_failure(f"{name} (path={source_path})", build.stderr)
            continue

        rendered_manifests[name] = build.stdout

        output = run_kubeconform(manifest_text=build.stdout)
        if verbose:
            print(f"\n-- flux build {name}")
            print(output, end="")
        result.add_kubeconform_output(output, problem_prefix=f"{name}: ")

    print_stage_result(result, "flux build", int(time.monotonic() - started_at), verbose)
    return result, rendered_manifests


# ---------------------------------------------------------------------------
# Semantic stage
# ---------------------------------------------------------------------------


@dataclass
class Manifest:
    source: str
    body: dict

    @property
    def kind(self) -> str | None:
        return self.body.get("kind")

    @property
    def metadata(self) -> dict:
        return self.body.get("metadata") or {}

    @property
    def namespace(self) -> str | None:
        return self.metadata.get("namespace")

    @property
    def name(self) -> str | None:
        return self.metadata.get("name")

    @property
    def spec(self) -> dict:
        return self.body.get("spec") or {}

    @property
    def index_key(self) -> tuple[str | None, str | None, str | None]:
        return (self.kind, self.namespace, self.name)


ManifestIndex = dict[tuple[str | None, str | None, str | None], Manifest]
SecretKeyIndex = dict[tuple[str | None, str | None], set[str]]


def load_manifests(source: str, manifest_text: str) -> list[Manifest]:
    return [
        Manifest(source=source, body=document)
        for document in yaml.safe_load_all(manifest_text)
        if isinstance(document, dict) and document.get("kind")
    ]


def iter_pod_specs(manifest: Manifest) -> Iterator[dict]:
    if manifest.kind not in WORKLOAD_KINDS:
        return

    workload_spec = manifest.spec
    if manifest.kind == "CronJob":
        workload_spec = (workload_spec.get("jobTemplate") or {}).get("spec") or {}

    yield (workload_spec.get("template") or {}).get("spec") or {}


def iter_containers(pod_spec: dict) -> Iterator[dict]:
    yield from pod_spec.get("containers") or []
    yield from pod_spec.get("initContainers") or []


class SemanticValidator:
    def __init__(self, manifests: list[Manifest]):
        self.manifests = manifests
        self.manifest_index: ManifestIndex = {
            manifest.index_key: manifest for manifest in manifests
        }
        self.secret_keys = self.build_secret_key_index()
        self.problems: list[str] = []

    def report_error(self, manifest: Manifest, message: str) -> None:
        self.problems.append(f"ERROR {manifest.source}: {message}")

    def run(self) -> list[str]:
        for manifest in self.manifests:
            self.check_ports(manifest)
        for manifest in self.manifests:
            self.check_routes(manifest)
        for manifest in self.manifests:
            self.check_secret_references(manifest)
        return self.problems

    # -- ports ---------------------------------------------------------------

    def check_ports(self, manifest: Manifest) -> None:
        allowed_protocols = sorted(PORT_PROTOCOLS)

        if manifest.kind == "Service":
            for port in manifest.spec.get("ports") or []:
                protocol = port.get("protocol", "TCP")
                if protocol not in PORT_PROTOCOLS:
                    port_label = port.get("name", port.get("port"))
                    self.report_error(
                        manifest,
                        f"Service {manifest.namespace}/{manifest.name} "
                        f"ports[{port_label}].protocol={protocol!r} "
                        f"is not one of {allowed_protocols} "
                        f"(use appProtocol for HTTP semantics)",
                    )

        for pod_spec in iter_pod_specs(manifest):
            for container in iter_containers(pod_spec):
                container_label = (
                    f"{manifest.kind} {manifest.name} container {container.get('name')}"
                )
                for port in container.get("ports") or []:
                    protocol = port.get("protocol", "TCP")
                    if protocol not in PORT_PROTOCOLS:
                        self.report_error(
                            manifest,
                            f"{container_label}: containerPort {port.get('containerPort')} "
                            f"protocol={protocol!r} is not one of {allowed_protocols}",
                        )
                    if "appProtocol" in port:
                        self.report_error(
                            manifest,
                            f"{container_label}: containerPort has no appProtocol field",
                        )

    # -- Gateway API routes --------------------------------------------------

    def check_routes(self, route: Manifest) -> None:
        if route.kind not in ROUTE_LISTENER_PROTOCOLS:
            return

        for parent_ref in route.spec.get("parentRefs") or []:
            if parent_ref.get("kind", "Gateway") == "Gateway":
                self.check_route_parent(route, parent_ref)

        for rule in route.spec.get("rules") or []:
            for backend_ref in rule.get("backendRefs") or []:
                if backend_ref.get("kind", "Service") == "Service":
                    self.check_route_backend(route, backend_ref)

    def check_route_parent(self, route: Manifest, parent_ref: dict) -> None:
        route_label = f"{route.kind} {route.namespace}/{route.name}"
        gateway_namespace = parent_ref.get("namespace", route.namespace)
        gateway_name = parent_ref.get("name")
        gateway = self.manifest_index.get(("Gateway", gateway_namespace, gateway_name))

        if gateway is None:
            self.report_error(
                route,
                f"{route_label}: parentRef Gateway {gateway_namespace}/{gateway_name} not found",
            )
            return

        listeners = gateway.spec.get("listeners") or []
        section_name = parent_ref.get("sectionName")
        if section_name is not None:
            listeners = [
                listener for listener in listeners if listener.get("name") == section_name
            ]
            if not listeners:
                self.report_error(
                    route,
                    f"{route_label}: sectionName {section_name!r} "
                    f"no listener named {section_name!r} "
                    f"on Gateway {gateway_namespace}/{gateway_name}",
                )

        allowed_protocols = ROUTE_LISTENER_PROTOCOLS[route.kind]
        protocol_matched_listeners = [
            listener for listener in listeners if listener.get("protocol") in allowed_protocols
        ]

        if listeners and not protocol_matched_listeners:
            listener_protocols = [listener.get("protocol") for listener in listeners]
            self.report_error(
                route,
                f"{route_label}: no matching listener "
                f"(route requires {sorted(allowed_protocols)}, "
                f"listener protocols {listener_protocols})",
            )

        for listener in protocol_matched_listeners:
            allowed_routes = listener.get("allowedRoutes") or {}
            allowed_namespaces_from = (allowed_routes.get("namespaces") or {}).get("from", "Same")
            if allowed_namespaces_from == "Same" and route.namespace != gateway_namespace:
                self.report_error(
                    route,
                    f"{route_label}: listener {listener.get('name')} defaults to "
                    f"allowedRoutes Same, so a route in namespace {route.namespace} "
                    f"cannot attach",
                )

    def check_route_backend(self, route: Manifest, backend_ref: dict) -> None:
        route_label = f"{route.kind} {route.namespace}/{route.name}"
        service_namespace = backend_ref.get("namespace", route.namespace)
        service_name = backend_ref.get("name")
        service = self.manifest_index.get(("Service", service_namespace, service_name))

        if service is None:
            self.report_error(
                route,
                f"{route_label}: backendRef Service {service_namespace}/{service_name} not found",
            )
            return

        service_port_identifiers = set()
        for port in service.spec.get("ports") or []:
            service_port_identifiers.add(port.get("port"))
            service_port_identifiers.add(port.get("name"))
        service_port_identifiers.discard(None)

        backend_port = backend_ref.get("port")
        if backend_port is not None and backend_port not in service_port_identifiers:
            self.report_error(
                route,
                f"{route_label}: backendRef {service_name} port={backend_port} "
                f"not found on the Service "
                f"(Service ports={sorted(service_port_identifiers, key=str)})",
            )

    # -- Secret references ---------------------------------------------------

    def build_secret_key_index(self) -> SecretKeyIndex:
        secret_keys: SecretKeyIndex = {}
        for manifest in self.manifests:
            if manifest.kind not in SECRET_KINDS:
                continue

            keys = set(manifest.body.get("data") or {})
            keys |= set(manifest.body.get("stringData") or {})
            keys |= set(manifest.spec.get("encryptedData") or {})
            keys |= set((manifest.spec.get("template") or {}).get("data") or {})
            secret_keys[(manifest.namespace, manifest.name)] = keys
        return secret_keys

    def check_secret_references(self, workload: Manifest) -> None:
        if workload.kind not in WORKLOAD_KINDS:
            return

        workload_label = f"{workload.kind} {workload.namespace}/{workload.name}"

        for pod_spec in iter_pod_specs(workload):
            for container in iter_containers(pod_spec):
                container_label = f"{workload_label} {container.get('name')}"
                self.check_container_env(workload, container, container_label)

            for volume in pod_spec.get("volumes") or []:
                self.check_secret_volume(workload, volume, workload_label)

    def check_container_env(self, workload: Manifest, container: dict, container_label: str) -> None:
        for env_var in container.get("env") or []:
            secret_key_ref = (env_var.get("valueFrom") or {}).get("secretKeyRef")
            if not secret_key_ref:
                continue

            secret_name = secret_key_ref.get("name")
            existing_keys = self.secret_keys.get((workload.namespace, secret_name))
            if existing_keys is None:
                self.report_error(
                    workload,
                    f"{container_label}: env {env_var.get('name')} -> "
                    f"Secret {secret_name} not found",
                )
            elif secret_key_ref.get("key") not in existing_keys:
                self.report_error(
                    workload,
                    f"{container_label}: env {env_var.get('name')} -> "
                    f"key {secret_key_ref.get('key')!r} not found "
                    f"(present: {sorted(existing_keys)})",
                )

        for env_source in container.get("envFrom") or []:
            secret_ref = env_source.get("secretRef")
            if secret_ref and (workload.namespace, secret_ref.get("name")) not in self.secret_keys:
                self.report_error(
                    workload,
                    f"{container_label}: envFrom -> Secret {secret_ref.get('name')} not found",
                )

    def check_secret_volume(self, workload: Manifest, volume: dict, workload_label: str) -> None:
        secret_volume = volume.get("secret")
        if not secret_volume:
            return

        secret_name = secret_volume.get("secretName")
        existing_keys = self.secret_keys.get((workload.namespace, secret_name))
        if existing_keys is None:
            self.report_error(
                workload,
                f"{workload_label}: volume {volume.get('name')} -> Secret {secret_name} not found",
            )
            return

        for item in secret_volume.get("items") or []:
            if existing_keys and item.get("key") not in existing_keys:
                self.report_error(
                    workload,
                    f"{workload_label}: volume {volume.get('name')} "
                    f"item key {item.get('key')!r} not found "
                    f"(present: {sorted(existing_keys)})",
                )


def validate_semantics(rendered_manifests: dict[str, str]) -> int:
    """Returns the number of problems found."""
    print_banner("semantic stage (Gateway/Route/Secret consistency)")
    if not rendered_manifests:
        print("SKIP: Previous stage rendered nothing")
        return 0

    started_at = time.monotonic()
    manifests = [
        manifest
        for kustomization_name, manifest_text in rendered_manifests.items()
        for manifest in load_manifests(f"{kustomization_name}.yaml", manifest_text)
    ]
    problems = SemanticValidator(manifests).run()

    if problems:
        print("\n".join(problems))
    print(
        f"-- semantic: {len(manifests)} items -> {len(problems)} problems "
        f"({int(time.monotonic() - started_at)}s)"
    )
    return len(problems)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def resolve_repository_root(argument: str | None) -> Path:
    if argument is not None:
        return Path(argument)

    git_toplevel = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    if git_toplevel.returncode != 0:
        print("Not a git repository. Pass the repository root as an argument", file=sys.stderr)
        sys.exit(2)
    return Path(git_toplevel.stdout.strip())


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate the Kubernetes manifests in this repository")
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="print every kubeconform result, including passed resources",
    )
    parser.add_argument(
        "repository_root",
        nargs="?",
        help="repository root (default: git top-level directory)",
    )
    arguments = parser.parse_args()

    repository_root = resolve_repository_root(arguments.repository_root)
    try:
        os.chdir(repository_root)
    except OSError as error:
        print(f"Cannot enter {repository_root}: {error}", file=sys.stderr)
        return 2

    stage_results = [
        validate_raw_files(arguments.verbose),
        validate_kustomize_builds(arguments.verbose),
    ]
    flux_result, rendered_manifests = validate_flux_builds(arguments.verbose)
    stage_results.append(flux_result)

    total_problem_count = sum(len(result.problems) for result in stage_results if result)
    total_problem_count += validate_semantics(rendered_manifests)

    print("\n================")
    if total_problem_count == 0:
        print("ALL PASS")
        return 0

    print(f"FAILED ({total_problem_count} problem lines)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
