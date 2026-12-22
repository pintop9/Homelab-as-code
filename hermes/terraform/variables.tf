variable "kubeconfig" {
  description = "kubeconfig file (minikube writes ~/.kube/config)"
  type        = string
  default     = "~/.kube/config"
}

variable "kube_context" {
  description = "kubeconfig context of the Hermes cluster"
  type        = string
  default     = "minikube"
}

variable "kagent_chart_version" {
  description = "kagent Helm chart version (same as the kagent CLI: `kagent version`)"
  type        = string
  default     = "1.0.0"
}

variable "kagent_values" {
  description = "extra kagent Helm values on top of hermes/kagent/kagent-values.yaml"
  type        = map(string)
  default = {
    "providers.default" = "ollama" # = defaultModelProvider: Ollama in kagent-config.yaml
  }
}

variable "ollama_host" {
  description = <<-EOT
    DNS name pods use for Ollama on the PC (the ExternalName of Service ollama/ollama). Default:
    host.minikube.internal, the minikube host, which minikube keeps in CoreDNS. WSL too:
    hermes/wsl/setup.sh relays that address to Ollama on Windows.
  EOT
  type        = string
  default     = "host.minikube.internal"
  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$", var.ollama_host)) && !can(regex("^[0-9.]+$", var.ollama_host))
    error_message = "ollama_host must be a DNS name, not an IP address (an ExternalName Service can't point at an IP)."
  }
}

variable "ssh_private_key_path" {
  description = "Hermes's SSH key for the Pi (hermes/install.sh creates it and copies it to the Pi)"
  type        = string
  default     = "~/.ssh/hermes_pi_ed25519"
}

variable "known_hosts_path" {
  description = "the Pi's SSH host key (public), checked into git"
  type        = string
  default     = "" # "" = hermes/ssh-mcp/known_hosts
}
