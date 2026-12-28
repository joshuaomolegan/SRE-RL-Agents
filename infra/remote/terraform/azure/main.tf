# Disposable VM for running incident environments on Azure.
# Opens SSH only, and only from var.allowed_cidr.

terraform {
  required_version = ">= 1.6"
  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = "= 5.16.0" }
  }
}

variable "location" {
  type    = string
  default = "uksouth"
}
variable "vm_size" {
  # 4 vCPU / 16 GiB; see the AWS module for sizing rationale.
  type    = string
  default = "Standard_D4s_v5"
}
variable "disk_gib" {
  type    = number
  default = 64
}
variable "disk_controller_type" {
  # v6+ sizes (e.g. Standard_D4s_v7) support only NVMe; v5 and older use SCSI.
  type    = string
  default = "SCSI"
}
variable "allowed_cidr" {
  description = "Your public IP as a /32, e.g. 203.0.113.7/32"
  type        = string
}
variable "ssh_public_key_path" {
  type    = string
  default = "~/.ssh/id_ed25519.pub"
}
variable "name" {
  type    = string
  default = "sre-lab"
}

variable "resource_group" {
  description = "Existing resource group; defaults to <name>-rg"
  type        = string
  default     = null
}
variable "assign_identity" {
  # Needed only for self-deallocation. Turn it off for VMs that run untrusted
  # agents: a container could otherwise ask the metadata service for its token.
  type    = bool
  default = true
}

provider "azurerm" {
  features {}
}

data "azurerm_resource_group" "this" {
  name = coalesce(var.resource_group, "${var.name}-rg")
}

resource "azurerm_virtual_network" "this" {
  name                = "${var.name}-vnet"
  address_space       = ["10.42.0.0/16"]
  location            = var.location
  resource_group_name = data.azurerm_resource_group.this.name
}

resource "azurerm_subnet" "this" {
  name                 = "default"
  resource_group_name  = data.azurerm_resource_group.this.name
  virtual_network_name = azurerm_virtual_network.this.name
  address_prefixes     = ["10.42.1.0/24"]
}

resource "azurerm_network_security_group" "this" {
  name                = "${var.name}-nsg"
  location            = var.location
  resource_group_name = data.azurerm_resource_group.this.name
  security_rule {
    name                       = "ssh"
    priority                   = 100
    direction                  = "Inbound"
    access                     = "Allow"
    protocol                   = "Tcp"
    source_port_range          = "*"
    destination_port_range     = "22"
    source_address_prefix      = var.allowed_cidr
    destination_address_prefix = "*"
  }
}

resource "azurerm_public_ip" "this" {
  name                = "${var.name}-ip"
  location            = var.location
  resource_group_name = data.azurerm_resource_group.this.name
  allocation_method   = "Static"
  sku                 = "Standard"
}

resource "azurerm_network_interface" "this" {
  name                = "${var.name}-nic"
  location            = var.location
  resource_group_name = data.azurerm_resource_group.this.name
  ip_configuration {
    name                          = "primary"
    subnet_id                     = azurerm_subnet.this.id
    private_ip_address_allocation = "Dynamic"
    public_ip_address_id          = azurerm_public_ip.this.id
  }
}

resource "azurerm_network_interface_security_group_association" "this" {
  network_interface_id      = azurerm_network_interface.this.id
  network_security_group_id = azurerm_network_security_group.this.id
}

resource "azurerm_linux_virtual_machine" "this" {
  name                  = var.name
  resource_group_name   = data.azurerm_resource_group.this.name
  location              = var.location
  size                  = var.vm_size
  disk_controller_type  = var.disk_controller_type
  admin_username        = "azureuser"
  network_interface_ids = [azurerm_network_interface.this.id]
  custom_data           = base64encode(file("${path.module}/../../cloud-init.yaml"))
  admin_ssh_key {
    username   = "azureuser"
    public_key = file(pathexpand(var.ssh_public_key_path))
  }
  os_disk {
    caching              = "ReadWrite"
    storage_account_type = "Premium_LRS"
    disk_size_gb         = var.disk_gib
  }
  source_image_reference {
    publisher = "Canonical"
    offer     = "ubuntu-24_04-lts"
    sku       = "server"
    version   = "latest"
  }
  dynamic "identity" {
    for_each = var.assign_identity ? [1] : []
    content {
      type = "SystemAssigned"
    }
  }
}

# Allow the VM to deallocate itself (stops compute billing)
resource "azurerm_role_assignment" "self_deallocate" {
  count                = var.assign_identity ? 1 : 0
  scope                = azurerm_linux_virtual_machine.this.id
  role_definition_name = "Virtual Machine Contributor"
  principal_id         = azurerm_linux_virtual_machine.this.identity[0].principal_id
}

output "ssh_host" {
  value = azurerm_public_ip.this.ip_address
}
output "ssh_user" {
  value = "azureuser"
}

