# A larger VM that runs many rollouts at once (rl-env-platform/).
#
# It wraps the azure module so that it has its own state and its own resource
# names. Changing vm_size in ../azure instead would replace the VM that
# single-incident validation runs on.

variable "allowed_cidr" {
  description = "Your public IP as a /32"
  type        = string
}
variable "location" {
  type    = string
  default = "eastus"
}
variable "vm_size" {
  # Approved 2026-12-28. Do not change without asking (CLAUDE.md).
  type    = string
  default = "Standard_D32as_v7"
}
variable "disk_gib" {
  type    = number
  default = 256
}

module "vm" {
  source               = "../azure"
  name                 = "sre-pack"
  resource_group       = "sre-lab-rg"
  location             = var.location
  vm_size              = var.vm_size
  disk_gib             = var.disk_gib
  disk_controller_type = "NVMe"
  allowed_cidr         = var.allowed_cidr
  assign_identity      = false # untrusted agents run here
}

output "ssh_host" {
  value = module.vm.ssh_host
}
output "ssh_user" {
  value = module.vm.ssh_user
}
