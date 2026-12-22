# Hermes on Kubernetes as code: kagent + steps 3–5 of hermes/README.md.
# The model (Ollama), the SSH key on the Pi and start-at-boot stay with
# hermes/install.sh --no-cluster (Linux). Windows: hermes/wsl/install.ps1 sets up everything itself.

locals {
  hermes_dir    = abspath("${path.module}/..")
  manifests_dir = "${local.hermes_dir}/manifests"
  known_hosts   = var.known_hosts_path != "" ? pathexpand(var.known_hosts_path) : "${local.hermes_dir}/ssh-mcp/known_hosts"
  # applied in this order: 01 needs kagent's CRDs, 02 needs the namespace, Secret and code
  hermes_files = ["01-modelconfig", "02-ssh-mcp", "03-harness", "04-agenttemplate", "05-agent"]
}

# ------------------------------------------------------------------ kagent
resource "helm_release" "kagent_crds" {
  name             = "kagent-crds"
  repository       = "oci://ghcr.io/kagent-dev/kagent/helm"
  chart            = "kagent-crds"
  version          = var.kagent_chart_version
  namespace        = "kagent"
  create_namespace = true
}

resource "helm_release" "kagent" {
  name       = "kagent"
  repository = "oci://ghcr.io/kagent-dev/kagent/helm"
  chart      = "kagent"
  version    = var.kagent_chart_version
  namespace  = "kagent"
  values     = [file("${local.hermes_dir}/kagent/kagent-values.yaml")]
  timeout    = 600
  wait       = true

  set = [for name, value in var.kagent_values : { name = name, value = value }]

  depends_on = [helm_release.kagent_crds]
}

# ------------------------------------------------------------------ 00: Ollama on the host
data "kubectl_file_documents" "ollama_bridge" {
  content = replace(file("${local.manifests_dir}/00-ollama-bridge.yaml"),
  "externalName: host.minikube.internal", "externalName: ${var.ollama_host}")
}

resource "kubectl_manifest" "ollama_bridge" {
  for_each  = data.kubectl_file_documents.ollama_bridge.manifests
  yaml_body = each.value
}

# ------------------------------------------------------------------ SSH tool server inputs
resource "kubernetes_namespace" "hermes_tools" {
  metadata {
    name = "hermes-tools"
  }
}

resource "kubernetes_secret" "ssh_key" {
  metadata {
    name      = "hermes-ssh-key"
    namespace = kubernetes_namespace.hermes_tools.metadata[0].name
  }
  data = {
    id_ed25519  = file(pathexpand(var.ssh_private_key_path))
    known_hosts = file(local.known_hosts)
  }
}

# ------------------------------------------------------------------ 01–05: Hermes
data "kubectl_file_documents" "hermes" {
  for_each = toset(local.hermes_files)
  content  = file("${local.manifests_dir}/${each.key}.yaml")
}

locals {
  hermes_docs = merge([
    for f in local.hermes_files : {
      for k, v in data.kubectl_file_documents.hermes[f].manifests : "${f} ${k}" => v
    }
  ]...)
}

resource "kubectl_manifest" "hermes" {
  for_each  = local.hermes_docs
  yaml_body = each.value
  depends_on = [
    helm_release.kagent,
    kubectl_manifest.ollama_bridge,
    kubernetes_secret.ssh_key,
  ]
}

# The tool server's code is in its image (hermes-image.yml pins the tag in 02-ssh-mcp.yaml).
# A new known_hosts only reaches it after a restart.
resource "terraform_data" "restart_ssh_tools" {
  triggers_replace = [
    sha256(file(local.known_hosts)),
  ]
  provisioner "local-exec" {
    command = "kubectl --context ${var.kube_context} -n hermes-tools rollout restart deploy/hermes-ssh"
  }
  depends_on = [kubectl_manifest.hermes]
}
