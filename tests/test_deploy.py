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


if __name__ == "__main__":
    unittest.main()
