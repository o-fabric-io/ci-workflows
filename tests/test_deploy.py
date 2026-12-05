"""Unit tests for the rules in deploy.py. Run: python -m unittest discover -s tests -v"""
import importlib.util
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "deploy", Path(__file__).resolve().parents[1] / ".github" / "actions" / "gitops-deploy" / "deploy.py")
deploy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deploy)

DEPLOYMENT = """
apiVersion: apps/v1
kind: Deployment
metadata: {name: api}
spec:
  template:
    spec:
      initContainers:
        - {name: migrate, image: "ghcr.io/acme/api:latest"}
      containers:
        - {name: api, image: "ghcr.io/acme/api:v1"}
        - {name: sidecar, image: "docker.io/library/nginx:1.27"}
"""


class Images(unittest.TestCase):
    def test_repo_of(self):
        self.assertEqual(deploy.repo_of("ghcr.io/acme/api:1.2"), "ghcr.io/acme/api")
        self.assertEqual(deploy.repo_of("ghcr.io/acme/api"), "ghcr.io/acme/api")
        self.assertEqual(deploy.repo_of("ghcr.io/acme/api@sha256:abc"), "ghcr.io/acme/api")
        self.assertEqual(deploy.repo_of("ghcr.io/acme/api:1.2@sha256:abc"), "ghcr.io/acme/api")
        self.assertEqual(deploy.repo_of("localhost:5000/api:1"), "localhost:5000/api")

    def test_set_image_tag_and_digest(self):
        self.assertEqual(deploy.set_image("a/b:old", {"a/b": "new"}), "a/b:new")
        self.assertEqual(deploy.set_image("a/b:old", {"a/b": "sha256:abc"}), "a/b@sha256:abc")
        self.assertEqual(deploy.set_image("a/c:old", {"a/b": "new"}), "a/c:old")

    def test_parse_images(self):
        self.assertEqual(deploy.parse_images("# c\na/b=1\n\n c/d = sha256:x \n"), {"a/b": "1", "c/d": "sha256:x"})
        with self.assertRaises(SystemExit):
            deploy.parse_images("no-equals")

    def test_images_applied_to_containers_and_init_containers(self):
        docs = deploy.process_docs(DEPLOYMENT, "acme", {"ghcr.io/acme/api": "sha-123"})
        spec = docs[0]["spec"]["template"]["spec"]
        self.assertEqual(spec["containers"][0]["image"], "ghcr.io/acme/api:sha-123")
        self.assertEqual(spec["initContainers"][0]["image"], "ghcr.io/acme/api:sha-123")
        self.assertEqual(spec["containers"][1]["image"], "docker.io/library/nginx:1.27")


class Rules(unittest.TestCase):
    def test_namespace_is_forced_to_the_project(self):
        docs = deploy.process_docs(DEPLOYMENT, "acme", {})
        self.assertEqual(docs[0]["metadata"]["namespace"], "acme")

    def test_custom_domain_passes_through_in_the_project_namespace(self):
        src = "apiVersion: foundations.io/v1\nkind: CustomDomain\nmetadata: {name: pay-acme}\nspec: {host: pay.acme.com.br, service: web}\n"
        docs = deploy.process_docs(src, "acme", {})
        self.assertEqual(docs[0]["kind"], "CustomDomain")
        self.assertEqual(docs[0]["metadata"]["namespace"], "acme")
        self.assertEqual(docs[0]["spec"]["host"], "pay.acme.com.br")

    def test_other_namespace_rejected(self):
        with self.assertRaises(SystemExit):
            deploy.process_docs("apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x, namespace: postgres}\n", "acme", {})

    def test_namespace_object_rejected(self):
        with self.assertRaises(SystemExit):
            deploy.process_docs("apiVersion: v1\nkind: Namespace\nmetadata: {name: acme}\n", "acme", {})

    def test_plaintext_secret_rejected(self):
        with self.assertRaises(SystemExit):
            deploy.process_docs("apiVersion: v1\nkind: Secret\nmetadata: {name: s}\nstringData: {a: b}\n", "acme", {})

    def test_cluster_scoped_rejected(self):
        for kind in ("ClusterRole", "ClusterRoleBinding", "CustomResourceDefinition", "StorageClass"):
            with self.assertRaises(SystemExit, msg=kind):
                deploy.process_docs(f"apiVersion: v1\nkind: {kind}\nmetadata: {{name: x}}\n", "acme", {})

    def test_sealed_secret_passes_through(self):
        docs = deploy.process_docs("apiVersion: bitnami.com/v1alpha1\nkind: SealedSecret\nmetadata: {name: s, namespace: acme}\nspec: {}\n", "acme", {})
        self.assertEqual(docs[0]["kind"], "SealedSecret")

    def test_empty_render_rejected(self):
        with self.assertRaises(SystemExit):
            deploy.process_docs("# nothing\n", "acme", {})


class Groups(unittest.TestCase):
    def test_parse_groups(self):
        self.assertEqual(deploy.parse_groups("APP_:app-secrets\n# c\nSTRIPE_:stripe"), [("APP_", "app-secrets"), ("STRIPE_", "stripe")])

    def test_bad_group(self):
        for bad in ("APP_", "APP_:Bad_Name", ":name"):
            with self.assertRaises(SystemExit, msg=bad):
                deploy.parse_groups(bad)

    def test_duplicate_secret_name(self):
        with self.assertRaises(SystemExit):
            deploy.parse_groups("A_:same\nB_:same")


class SecretChecksums(unittest.TestCase):
    WORKLOADS = """
apiVersion: apps/v1
kind: Deployment
metadata: {name: api}
spec:
  template:
    spec:
      containers:
        - name: api
          image: a/b:1
          envFrom: [{secretRef: {name: app-secrets}}, {secretRef: {name: valkey}}]
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: worker}
spec:
  template:
    spec:
      containers:
        - name: w
          image: a/b:1
          env: [{name: X, valueFrom: {secretKeyRef: {name: other, key: x}}}]
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: mounted}
spec:
  template:
    spec:
      containers: [{name: m, image: a/b:1}]
      volumes: [{name: v, secret: {secretName: app-secrets}}]
---
apiVersion: batch/v1
kind: Job
metadata: {name: migrate}
spec:
  template:
    spec:
      containers: [{name: j, image: a/b:1, envFrom: [{secretRef: {name: app-secrets}}]}]
"""

    def docs(self):
        return deploy.process_docs(self.WORKLOADS, "acme", {})

    def annotation(self, doc):
        return doc["spec"]["template"].get("metadata", {}).get("annotations", {}).get("checksum.foundations.io/secrets")

    def test_only_workloads_that_use_the_secret_are_annotated(self):
        docs = self.docs()
        n = deploy.annotate_secret_checksums(docs, {"app-secrets": "fp1"})
        by = {d["metadata"]["name"]: d for d in docs}
        self.assertEqual(n, 2)
        self.assertIsNotNone(self.annotation(by["api"]))        # envFrom
        self.assertIsNotNone(self.annotation(by["mounted"]))    # volume
        self.assertIsNone(self.annotation(by["worker"]))        # uses a Secret this pipeline does not manage
        self.assertIsNone(self.annotation(by["migrate"]))       # Jobs are not restarted

    def test_checksum_changes_with_the_secret_and_only_then(self):
        def value(fp):
            docs = self.docs()
            deploy.annotate_secret_checksums(docs, {"app-secrets": fp})
            return self.annotation(next(d for d in docs if d["metadata"]["name"] == "api"))
        self.assertEqual(value("fp1"), value("fp1"))
        self.assertNotEqual(value("fp1"), value("fp2"))

    def test_checksum_ignores_secrets_the_pipeline_does_not_own(self):
        docs = self.docs()
        deploy.annotate_secret_checksums(docs, {"app-secrets": "fp1"})
        a = self.annotation(next(d for d in docs if d["metadata"]["name"] == "api"))
        docs = self.docs()
        deploy.annotate_secret_checksums(docs, {"app-secrets": "fp1", "valkey": "fp9"})
        b = self.annotation(next(d for d in docs if d["metadata"]["name"] == "api"))
        self.assertNotEqual(a, b)   # valkey is also used by api, so it counts when it is one of the managed groups

    def test_referenced_secrets(self):
        spec = {"containers": [{"env": [{"valueFrom": {"secretKeyRef": {"name": "a"}}}], "envFrom": [{"secretRef": {"name": "b"}}]}],
                "initContainers": [{"envFrom": [{"secretRef": {"name": "c"}}]}],
                "volumes": [{"secret": {"secretName": "d"}}, {"projected": {"sources": [{"secret": {"name": "e"}}]}}]}
        self.assertEqual(deploy.referenced_secrets(spec), {"a", "b", "c", "d", "e"})

if __name__ == "__main__":
    unittest.main()
