#!/usr/bin/env python3
"""Render an application's manifests, seal its secrets and publish them into the foundations GitOps repository.

Runs inside the `gitops-deploy` composite action (see action.yml), but works on a laptop too:

  python deploy.py --project acme --src deploy --foundations-dir ../foundations \
      --images "ghcr.io/acme/api=sha-1a2b3c4" --secret-groups "APP_:app-secrets" --secrets-env ALL_SECRETS

Steps: render -> seal secrets -> validate -> (publish). Everything the application owns ends up in
gitops/projects/<project>/<environment>/app/ of the foundations repository; nothing else in the project directory is touched.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

CLUSTER_SCOPED = {
    "ClusterRole", "ClusterRoleBinding", "CustomResourceDefinition", "PersistentVolume", "StorageClass", "IngressClass",
    "PriorityClass", "ValidatingWebhookConfiguration", "MutatingWebhookConfiguration", "APIService",
}
NAME_RE = re.compile(r"^[a-z]([a-z0-9-]{0,40}[a-z0-9])?$")
POD_SPEC_PATHS = (("spec",), ("spec", "template", "spec"), ("spec", "jobTemplate", "spec", "template", "spec"))


def die(msg: str) -> None:
    print(f"::error::{msg}")
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def run(cmd: list[str], cwd: Path | None = None, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if check and proc.returncode != 0:
        die(f"{' '.join(cmd[:4])} failed:\n{proc.stdout}{proc.stderr}".rstrip())
    return proc


# ---------------------------------------------------------------- render

def render_source(src: Path, project: str, helm_values: list[str]) -> str:
    """Kustomize if there is a kustomization.yaml, Helm if there is a Chart.yaml, else the YAML files as they are."""
    if (src / "kustomization.yaml").exists() or (src / "kustomization.yml").exists():
        return run(["kubectl", "kustomize", str(src)]).stdout
    if (src / "Chart.yaml").exists():
        cmd = ["helm", "template", project, str(src), "--namespace", project, "--include-crds"]
        for v in helm_values:
            cmd += ["-f", str(src / v)]
        return run(cmd).stdout
    files = [f for f in sorted(src.rglob("*")) if f.is_file() and f.suffix in (".yaml", ".yml")]
    if not files:
        die(f"no manifests found in {src}")
    return "\n---\n".join(f.read_text(encoding="utf-8") for f in files)


def parse_images(text: str) -> dict[str, str]:
    """Lines of `repository=tag` (or `repository=sha256:digest`). Blank lines and # comments are ignored."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            die(f"images: expected repository=tag, got {line!r}")
        repo, _, tag = line.partition("=")
        out[repo.strip()] = tag.strip()
    return out


def repo_of(image: str) -> str:
    """ghcr.io/acme/api:1.2@sha256:... -> ghcr.io/acme/api"""
    repo = image.split("@")[0]
    if ":" in repo.rsplit("/", 1)[-1]:
        repo = repo.rsplit(":", 1)[0]
    return repo


def set_image(image: str, mapping: dict[str, str]) -> str:
    repo = repo_of(image)
    if repo in mapping:
        tag = mapping[repo]
        return f"{repo}@{tag}" if tag.startswith("sha256:") else f"{repo}:{tag}"
    return image


def apply_images(doc: dict, mapping: dict[str, str], used: set[str]) -> None:
    for path in POD_SPEC_PATHS:
        node = doc
        for key in path:
            node = node.get(key) if isinstance(node, dict) else None
            if node is None:
                break
        if not isinstance(node, dict):
            continue
        for field in ("containers", "initContainers"):
            for c in node.get(field) or []:
                if isinstance(c, dict) and isinstance(c.get("image"), str):
                    if repo_of(c["image"]) in mapping:
                        used.add(repo_of(c["image"]))
                    c["image"] = set_image(c["image"], mapping)


def process_docs(rendered: str, project: str, mapping: dict[str, str]) -> list[dict]:
    docs: list[dict] = []
    used: set[str] = set()
    for doc in yaml.safe_load_all(rendered):
        if not isinstance(doc, dict) or not doc.get("kind"):
            continue
        kind, meta = doc["kind"], doc.setdefault("metadata", {})
        name = meta.get("name", "?")
        if kind == "Namespace":
            die(f"{kind}/{name}: the namespace is owned by the platform (created with `project.py new {project}`), remove it from the manifests")
        if kind in CLUSTER_SCOPED:
            die(f"{kind}/{name}: applications may not create cluster-scoped objects")
        if kind == "Secret":
            die(f"Secret/{name}: plaintext Secrets are not allowed. Pass the values as GitHub secrets (secret-groups) and reference the Secret by name")
        ns = meta.get("namespace")
        if ns not in (None, project):
            die(f"{kind}/{name}: namespace '{ns}' is not the project namespace '{project}'")
        meta["namespace"] = project
        apply_images(doc, mapping, used)
        docs.append(doc)
    for repo in mapping:
        if repo not in used:
            print(f"::warning::image {repo} is not used by any container in the rendered manifests")
    if not docs:
        die("the manifests rendered to nothing")
    return docs


def write_rendered(docs: list[dict], app_dir: Path) -> None:
    # Replace everything the application owned before, except secrets/ (handled by seal_groups, which skips unchanged ones).
    if app_dir.exists():
        for child in app_dir.iterdir():
            if child.name == "secrets":
                continue
            shutil.rmtree(child) if child.is_dir() else child.unlink()
    app_dir.mkdir(parents=True, exist_ok=True)
    # No commit hash in the header: a file only changes when its content does. The source commit is in the git message.
    header = "# Rendered by ci-workflows. Do not edit: the next deploy replaces everything in this directory.\n"
    seen: set[str] = set()
    for doc in docs:
        fname = f"{doc['kind'].lower()}-{doc['metadata']['name']}.yaml".replace("/", "-").replace(":", "-")
        if fname in seen:
            die(f"two objects render to {fname}")
        seen.add(fname)
        (app_dir / fname).write_text(header + yaml.safe_dump(doc, sort_keys=False, default_flow_style=False, width=1000),
                                     encoding="utf-8", newline="\n")
    print(f"rendered {len(docs)} objects into {app_dir.as_posix()}")


# ---------------------------------------------------------------- restart on secret change

WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet"}


def referenced_secrets(pod_spec: dict) -> set[str]:
    """Names of Secrets a pod template reads: env valueFrom, envFrom, volumes (including projected)."""
    names: set[str] = set()
    for field in ("containers", "initContainers"):
        for c in pod_spec.get(field) or []:
            for e in c.get("env") or []:
                ref = (e.get("valueFrom") or {}).get("secretKeyRef") or {}
                if ref.get("name"):
                    names.add(ref["name"])
            for ef in c.get("envFrom") or []:
                if (ef.get("secretRef") or {}).get("name"):
                    names.add(ef["secretRef"]["name"])
    for v in pod_spec.get("volumes") or []:
        if (v.get("secret") or {}).get("secretName"):
            names.add(v["secret"]["secretName"])
        for src in (v.get("projected") or {}).get("sources") or []:
            if (src.get("secret") or {}).get("name"):
                names.add(src["secret"]["name"])
    return names


def secret_fingerprints(app_dir: Path, groups: list[tuple[str, str]]) -> dict[str, str]:
    """The keyed fingerprint project.py wrote into each sealed file. It changes exactly when a secret's values change."""
    out: dict[str, str] = {}
    for _, name in groups:
        f = app_dir / "secrets" / f"{name}.sealed.yaml"
        m = re.search(r"^# fingerprint: (\S+)$", f.read_text(encoding="utf-8"), re.MULTILINE) if f.exists() else None
        out[name] = m.group(1) if m else "unversioned"
    return out


def annotate_secret_checksums(docs: list[dict], fingerprints: dict[str, str]) -> int:
    """Kubernetes does not restart pods when a Secret changes (env vars are read at start). Put a checksum of the
    secrets a workload uses on its pod template: a new secret value changes the template, and the rollout follows."""
    n = 0
    for doc in docs:
        if doc["kind"] not in WORKLOADS:
            continue
        template = (doc.get("spec") or {}).get("template") or {}
        used = sorted(referenced_secrets(template.get("spec") or {}) & fingerprints.keys())
        if not used:
            continue
        digest = hashlib.sha256("\n".join(f"{u}={fingerprints[u]}" for u in used).encode()).hexdigest()[:16]
        template.setdefault("metadata", {}).setdefault("annotations", {})["checksum.foundations.io/secrets"] = digest
        n += 1
    return n

# ---------------------------------------------------------------- secrets

def parse_groups(text: str) -> list[tuple[str, str]]:
    groups: list[tuple[str, str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        prefix, _, name = line.partition(":")
        if not prefix or not NAME_RE.match(name):
            die(f"secret-groups: expected PREFIX:secret-name (a DNS label), got {line!r}")
        groups.append((prefix, name))
    names = [n for _, n in groups]
    if len(set(names)) != len(names):
        die("secret-groups: a secret name is used twice")
    return groups


def seal_groups(fdir: Path, project: str, groups: list[tuple[str, str]], secrets_env: str, fingerprint_env: str | None, app_dir: Path) -> None:
    sdir = app_dir / "secrets"
    wanted = {f"{name}.sealed.yaml" for _, name in groups}
    if sdir.exists():
        for f in sdir.glob("*.sealed.yaml"):
            if f.name not in wanted:
                f.unlink()
                print(f"removed stale {f.name}")
    for prefix, name in groups:
        cmd = [sys.executable, "scripts/project.py", "secret", project, name, "--json-env", secrets_env, "--env-prefix", prefix,
               "--out", str(sdir / f"{name}.sealed.yaml")]
        if fingerprint_env:
            cmd += ["--fingerprint-key-env", fingerprint_env]
        proc = subprocess.run(cmd, cwd=fdir, capture_output=True, text=True)
        if proc.returncode != 0:
            die(f"sealing {name} failed (are there GitHub secrets whose names start with {prefix}?): {proc.stderr.strip()}")
        print(proc.stdout.strip())


# ---------------------------------------------------------------- git

def git(fdir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return run(["git", *args], cwd=fdir, check=check)


def publish(fdir: Path, rel: str, branch: str, message: str, name: str, email: str) -> dict:
    git(fdir, "config", "user.name", name)
    git(fdir, "config", "user.email", email)
    git(fdir, "add", "-A", rel)
    changed = git(fdir, "diff", "--cached", "--name-status", "--", rel).stdout.strip()
    if not changed:
        print("nothing changed: the cluster already has this version")
        return {"changed": "false", "commit": git(fdir, "rev-parse", "HEAD").stdout.strip(), "files": ""}
    git(fdir, "commit", "-q", "-m", message)
    for attempt in range(1, 6):
        push = git(fdir, "push", "origin", f"HEAD:{branch}", check=False)
        if push.returncode == 0:
            break
        print(f"push rejected (attempt {attempt}), rebasing on {branch}")
        reb = git(fdir, "pull", "--rebase", "origin", branch, check=False)
        if reb.returncode != 0:
            git(fdir, "rebase", "--abort", check=False)
            die(f"rebase failed:\n{reb.stdout}{reb.stderr}")
    else:
        die("could not push after 5 attempts")
    return {"changed": "true", "commit": git(fdir, "rev-parse", "HEAD").stdout.strip(), "files": changed}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--project", required=True, help="project name in the foundations repository")
    p.add_argument("--environment", default="production", help="environment (default production); the namespace is <project>-<environment>")
    p.add_argument("--src", required=True, help="directory with the application's manifests")
    p.add_argument("--foundations-dir", required=True, help="a clone of the foundations repository")
    p.add_argument("--images", default="", help="lines of repository=tag")
    p.add_argument("--helm-values", default="", help="Helm only: values files relative to --src, one per line")
    p.add_argument("--secret-groups", default="", help="lines of PREFIX:secret-name")
    p.add_argument("--secrets-env", default="ALL_SECRETS", help="environment variable holding the JSON of all secrets")
    p.add_argument("--fingerprint-key-env", default="", help="environment variable with the key used to skip unchanged secrets")
    p.add_argument("--source-ref", default="local", help="repository@sha, recorded in headers and the commit message")
    p.add_argument("--title", default="", help="one-line description for the commit message")
    p.add_argument("--branch", default="main")
    p.add_argument("--publish", action="store_true", help="commit and push (without it: render and validate only)")
    p.add_argument("--git-name", default="ci-workflows")
    p.add_argument("--git-email", default="ci-workflows@users.noreply.github.com")
    a = p.parse_args()

    for label, val in (("project", a.project), ("environment", a.environment)):
        if not NAME_RE.match(val):
            die(f"{label} must be a DNS label")
    ns = f"{a.project}-{a.environment}"
    fdir = Path(a.foundations_dir).resolve()
    src = Path(a.src).resolve()
    if not (fdir / "scripts" / "project.py").exists():
        die(f"{fdir} is not a foundations checkout")
    env_dir = fdir / "gitops" / "projects" / a.project / a.environment
    if not env_dir.is_dir():
        die(f"gitops/projects/{a.project}/{a.environment} does not exist in the foundations repository: onboard it first "
            f"(python scripts/project.py new {a.project} --env {a.environment} [--postgres] [--valkey]) and merge it")
    if not src.is_dir():
        die(f"{src} is not a directory")
    app_dir = env_dir / "app"

    docs = process_docs(render_source(src, ns, a.helm_values.split()), ns, parse_images(a.images))
    groups = parse_groups(a.secret_groups)
    if groups or (app_dir / "secrets").exists():
        seal_groups(fdir, ns, groups, a.secrets_env, a.fingerprint_key_env or None, app_dir)
    restarted = annotate_secret_checksums(docs, secret_fingerprints(app_dir, groups)) if groups else 0
    if restarted:
        print(f"added a secret checksum to {restarted} workload(s): they restart when a secret value changes")
    write_rendered(docs, app_dir)

    print("== validating")
    proc = subprocess.run([sys.executable, "scripts/ci/validate_gitops.py", "--project", a.project, "--env", a.environment], cwd=fdir, capture_output=True, text=True)
    print(proc.stdout.rstrip())
    if proc.returncode != 0:
        die(f"validation failed:\n{proc.stdout}{proc.stderr}".rstrip())

    result = {"changed": "unknown", "commit": "", "files": ""}
    if a.publish:
        title = a.title or f"deploy {a.source_ref}"
        result = publish(fdir, app_dir.relative_to(fdir).as_posix(), a.branch, f"deploy({a.project}/{a.environment}): {title}\n\nSource: {a.source_ref}", a.git_name, a.git_email)
    else:
        print("dry run: nothing was committed")
        result["changed"] = "dry-run"

    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
            fh.write(f"changed={result['changed']}\ncommit={result['commit']}\n")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(f"### GitOps deploy: {a.project}/{a.environment}\n\n- source: `{a.source_ref}`\n- result: **{result['changed']}**\n")
            if result["commit"]:
                fh.write(f"- foundations commit: `{result['commit'][:10]}`\n")
            if result["files"]:
                fh.write("\n```\n" + result["files"] + "\n```\n")


if __name__ == "__main__":
    main()
