output "next_steps" {
  value = <<-EOT
    Hermes is applied. Check:   kagent agent get hermes        (READY True)
    The Pi's bot reaches it through the port-forward on this PC (systemd hermes-a2a /
    Task Scheduler "Hermes"): HERMES_URL=http://<this-pc>:8083 in scripts/gsbot/.env
  EOT
}
