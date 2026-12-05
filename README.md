# ci-workflows

Shared GitHub Actions for the foundations platform. An application repository keeps its own manifests; these workflows **render** them, **seal** their secrets, **validate** the result and **publish** it to the GitOps repository ([`o-fabric-io/foundations`](https://github.com/o-fabric-io/foundations)). Argo CD deploys from there.

```
application repo                          this repo                            foundations repo
deploy/  (Kustomize, Helm or YAML)  ->  render, seal secrets, validate  ->  gitops/projects/<project>/<environment>/app/  ->  Argo CD  ->  cluster
GitHub secrets APP_*                     (same checks as foundations CI)
```

This repository is **public** on purpose, so repositories in any organization can call it. It contains no secrets and nothing about the hosts. Secrets stay in the calling repository; the only thing a caller needs from the platform is the project in `foundations` and a deploy key.

## Use it

Add a workflow to the application repository. Pull requests only render and validate (no secrets, no approvals needed); `main` publishes. `workflow_dispatch` lets you redeploy after changing a secret, because changing a GitHub secret does not trigger a run by itself.

```yaml
name: Deploy
on:
  pull_request:
  push:
    branches: [main]
  workflow_dispatch:

jobs:
  check:                                     # pull requests: render + validate only
    if: github.event_name == 'pull_request'
    uses: o-fabric-io/ci-workflows/.github/workflows/gitops-deploy.yml@main
    with:
      project: acme                          # directory in foundations: gitops/projects/acme/<environment>
      path: deploy/overlays/production       # Kustomize, Helm chart or plain YAML
      images: ghcr.io/acme/api=sha-${{ github.sha }}
      publish: false
    secrets: inherit

  deploy:                                    # main / manual run: seal secrets and publish
    if: github.event_name != 'pull_request'
    uses: o-fabric-io/ci-workflows/.github/workflows/gitops-deploy.yml@main
    with:
      project: acme
      path: deploy/overlays/production
      images: ghcr.io/acme/api=sha-${{ github.sha }}
      secret-groups: |
        APP_:app-secrets
      environment: production                # GitHub Environment holding the APP_* secrets
    secrets: inherit
```
Build and push the image in an earlier job and reference it by tag or digest in `images`. The deploy job runs on the shared runner pool (`runs-on` input, default `["self-hosted","foundations"]`).

### Inputs

| Input | Default | Meaning |
|---|---|---|
| `project` | required | Project in foundations. Its environment must exist (`scripts/project.py new <project> --env <environment>`). |
| `path` | `deploy` | Directory with the manifests. A `kustomization.yaml` means Kustomize, a `Chart.yaml` means Helm, otherwise every YAML file is used as is. |
| `images` | | One `repository=tag` per line (`repository=sha256:...` for a digest). Replaces the image of every container and init container that uses that repository. |
| `helm-values` | | Helm only: values files relative to `path`, one per line. |
| `secret-groups` | | One `PREFIX:secret-name` per line: see below. |
| `environment` | `production` in foundations | Selects `gitops/projects/<project>/<environment>/` and the namespace `<project>-<environment>`. When set it is also the GitHub Environment whose secrets (and approvals) apply; empty = repository secrets only. |
| `publish` | `true` | `false` renders and validates only. Use it on pull requests. |
| `foundations-repo` / `foundations-ref` | `o-fabric-io/foundations` / `main` | Where to publish. |
| `kubeseal-version` | `0.41.2` | Must match the Sealed Secrets controller in the cluster. |
| `runs-on` | `["self-hosted","foundations"]` | JSON for `runs-on`. |

Secret `FOUNDATIONS_DEPLOY_KEY`: the private half of a deploy key with **write** access to the foundations repository. Required when `publish` is true.

You can also use the building block directly in your own job: `uses: o-fabric-io/ci-workflows/.github/actions/gitops-deploy@main` (inputs as above, plus `secrets-json: ${{ toJSON(secrets) }}` and `deploy-key`).

## Secrets

GitHub secrets named with a prefix become one Kubernetes Secret. With `secret-groups: APP_:app-secrets`:

| GitHub secret | Key in the Kubernetes Secret `app-secrets` |
|---|---|
| `APP_DB_PASSWORD` | `DB_PASSWORD` |
| `APP_JWT_SECRET` | `JWT_SECRET` |
| `GITHUB_TOKEN`, `OTHER` | not read |

The pod uses it with `envFrom: [{secretRef: {name: app-secrets}}]`. The values are encrypted with the cluster's public certificate (Sealed Secrets): only the cluster can decrypt them, and the result is safe to commit. A secret is only rewritten when its values change (a keyed fingerprint avoids noisy commits). Removing a group removes its sealed file. Several groups give several Secrets.

**Pods restart by themselves when a secret changes.** Kubernetes does not restart pods when a Secret changes (environment variables are read at start), so the pipeline puts a checksum of the secrets a workload uses on its pod template (checksum.foundations.io/secrets, for Deployments, StatefulSets and DaemonSets). A new value changes the checksum, which changes the Deployment, which rolls out. Jobs are not touched.

**Changing a secret:** gh secret set APP_NAME --env production --repo <owner>/<repo>, then run the deploy workflow again (gh workflow run deploy.yml --ref main or re-run the last run). To remove a key, delete the GitHub secret and deploy again.

The platform also creates `postgres` and `valkey` Secrets in the project namespace when the project is onboarded with `--postgres` / `--valkey`; reference them the same way.

## Custom domains for your customers

To serve a customer''s own domain (Cloudflare for SaaS), put a `CustomDomain` in your manifests like any other object. The platform controller registers the hostname with Cloudflare, creates the Ingress, and reports progress in `status`:

```yaml
apiVersion: foundations.io/v1
kind: CustomDomain
metadata:
  name: pay-acme-com-br
spec:
  host: pay.acme.com.br          # the customer's own name: lowercase, not under our zone
  service: checkout              # a Service in this namespace
  port: 80                       # default 80
  validation: http               # http (default) or txt (validate the certificate with a TXT record first)
  customer: acme                 # free label
```

The customer then points a CNAME at the platform's connect hostname (`kubectl get customdomain` shows it in `status.cnameTarget`). Nothing else is needed in your pipeline: the object is published like the rest of `app/`. A host can be claimed once across all projects (the validation fails otherwise), and removing the object leaves the hostname registered in Cloudflare unless it carries the annotation `foundations.io/deletion-policy: delete`. See `docs/projects.md` in the foundations repository.

## What the pipeline guarantees (and refuses)

- Everything the application owns lands in `gitops/projects/<project>/<environment>/app/` and is **replaced as a whole** on each deploy. Nothing else in the environment directory (namespace, database and Valkey credentials) is touched.
- Refused, with a message: a `Namespace` object, any cluster-scoped object (`ClusterRole`, `CustomResourceDefinition`, ...), a plaintext `Secret`, a namespace other than `<project>-<environment>`. Unset namespaces are set to it.
- The result is validated with the foundations repository's own checks (`validate_gitops.py --project <p> --env <e>`: schema, pinned image tags, no plaintext secrets, project scope) **before** anything is committed.
- Nothing changed means no commit: re-running a deploy is safe. A failed run publishes nothing.
- One deploy per project and environment at a time (`concurrency`); the push rebases and retries when other projects deploy at the same moment.
- The commit message carries the source repository and commit (`deploy(acme): ... Source: acme/api@<sha>`).

## Security notes

- **The deploy key can write to the GitOps repository's `main`**, and Argo CD applies what lands there. Keep it as an Actions secret limited to the repositories that deploy, ideally in a protected GitHub Environment, and use a different key per organization. The validation limits what an application can ask for (own namespace, no cluster-scoped objects), but it is not a substitute for protecting the key. A GitHub App with a short-lived token is the better long-term replacement.
- Secrets pass through the job as one JSON object. GitHub masks each value in logs; only names starting with a configured prefix are read.
- The runner pool must be private. This repository's own workflows run on GitHub-hosted runners only, so a pull request from a fork never reaches the shared hosts.
- `kubeseal` is downloaded from the Sealed Secrets release and verified against its published checksums.

## Development

```
python -m pip install pyyaml
python -m unittest discover -s tests -v
```

The unit tests cover the rendering rules. The full pipeline was exercised against a scratch foundations repository: first deploy, identical re-run (no commit), image-only change (one line), secret rotation (only the sealed file), removed secret group, and a prefix with no secrets (fails, nothing pushed); a sealed secret it produced decrypted in the cluster to the exact input values.

Versioning: callers use `@main` for now. Tag releases (`v1`) once the interface settles; the reusable workflow references the action at `@main`, so move that reference when tagging.
